"""命令动作组合层（P1.6）：把「快照投影」与「链基座」组合成一次快照动作。

为什么单列一层，而不是放进 `snapshot/` 包：`snapshot` 只准依赖 `core`（分层铁律，
见 `tests/test_snapshot_architecture.py`），而快照**动作**必须同时触达
`adapters`（从工作树读附件字节）与 `store`（CAS + 账本）。CLI 与将来的 MCP 桥 /
arca 业务层都复用这一份组合，避免命令层各写一遍（P1.6 返修 P3-6）。

本模块是**动作**层，不含协议（回执/错误码归 cli.py），也不做决策（触发由调用方给）。
"""

from __future__ import annotations

import hashlib
from typing import Any, Mapping

from .adapters.filesystem import backend, layout
from .adapters.filesystem.errors import AdapterRejected
from .snapshot import SnapshotDocument, normalize_scope, snapshot_document, subtree_scope
from .snapshot.errors import E_SNAPSHOT_BLOB, SnapshotError
from .store import RecoveryPayload


def materialize_blobs(store: Any, result: Any, *, file_ids: Any = None) -> dict[str, str]:
    """把工作树里声明的附件字节写入 CAS（幂等），返回 `file_id → 摘要`。

    按清单**声明**校验 sha256：写进去的字节必须与 `FileRecord.sha256` 一致，
    否则下一次 load 立刻 `file_hash_mismatch`——等于受管写入自己制造损坏。
    `layout.read_bytes_required` 负责把「不可读」与「不存在」分开报。

    `file_ids` 非空时只写这些文件（子树快照只物化子树内附件；P1.10 R1）。
    """

    wanted = None if file_ids is None else set(file_ids)
    digests: dict[str, str] = {}
    for file_id, record in sorted(result.model.files.items()):
        if wanted is not None and file_id not in wanted:
            continue
        relative = result.file_paths.get(file_id, "")
        if not relative:
            raise AdapterRejected(
                "invalid_tree", f"文件没有物理绑定：{file_id}", object_id=file_id
            )
        data = layout.read_bytes_required(result.space_ref, relative, subject=file_id)
        actual = hashlib.sha256(data).hexdigest()
        if actual != record.sha256 or len(data) != record.size:
            raise SnapshotError(
                E_SNAPSHOT_BLOB,
                f"{file_id} 字节与清单不符（声明 {record.sha256[:12]}/{record.size}B，"
                f"实测 {actual[:12]}/{len(data)}B）",
            )
        digests[file_id] = store.cas.put(data)
    return digests


def snapshot_into_store(
    store: Any,
    root: str,
    *,
    label: str,
    trigger: str,
    parent: str | None = None,
    created_at: str | None = None,
    coverage: Mapping[str, Any] | None = None,
    subtree: str | None = None,
) -> tuple[SnapshotDocument, Any, Any]:
    """快照动作全链：严格读 → 语义投影 → 文档/附件字节入 CAS → 账本追加。

    返回 `(document, record, load_result)`；`load_result` 供调用方报告一致性等级。
    账本行是**提交点**（01 §2.4）：字节先入池（幂等），文档摘要与 blob_manifest
    都指向池中已存在的对象。

    - 严格入口：坏树 / 上次受管写入未闭合（面包屑在场）→ `AdapterRejected`；
    - `store` 只需 `FilesystemStore`（或任何提供 `cas.put` 与 `ledger.append_snapshot` 的同形门面）。
    - `subtree`（R1）：只冻结该 Page 子树；scope 写 `subtree:<page_id>`，账本行 scope 同值。
    """

    model = backend.load_space_model(root)  # 严格入口：坏树 / 未闭合发布直接拒（mixed 等级不拒）
    result = backend.load_space(root)  # 只为取本次读取的一致性等级（不进语义哈希）
    scope = normalize_scope(subtree_scope(subtree) if subtree else None)
    document = snapshot_document(
        model,
        parent=parent,
        trigger=trigger,
        created_at=created_at,
        consistency=result.consistency,
        coverage=coverage,
        scope=scope,
    )
    store.cas.put(document.document_bytes)
    # 子树快照只物化子树内附件（否则「多出来的 blob」会被下面的覆盖检查拒绝）
    document_files = {
        str(entry["file_id"]) for entry in document.semantics.get("files") or ()
    }
    digests = materialize_blobs(store, result, file_ids=document_files)
    expected = set(document.objects)
    if set(digests.values()) != expected:
        missing = sorted(expected - set(digests.values()))
        extra = sorted(set(digests.values()) - expected)
        raise SnapshotError(
            E_SNAPSHOT_BLOB,
            f"附件字节未覆盖快照文档的 blob_manifest（缺 {missing[:3]}，多 {extra[:3]}）",
        )
    record = store.ledger.append_snapshot(
        snap_id=document.snap_id,
        label=label,
        trigger=trigger,
        semantic_hash=document.semantic_hash,
        recovery_payload=RecoveryPayload(**document.payload()),
        parent=parent,
        scope=scope,
    )
    return document, record, result


__all__ = ["materialize_blobs", "snapshot_into_store"]
