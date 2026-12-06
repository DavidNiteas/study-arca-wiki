"""Page 自持对象存储（version-chain 01 §2.3 / §3）：`<page>/files/objects/ab/cd/<sha256>`。

三条锁定语义（工单 01 §2，用户已拍板）：

1. **单一所有者**：对象只属于一个 Page，路径就挂在它自己的 `files/objects/` 下；
   不存在 Space 级共享池，因此**零跨页去重**（同 sha 出现在两个 Page 就是两份字节）。
2. **不进 git**：这里是字节域；git 只收文本域（manifest 声明 `storage/objects`）。
3. **内容是地址**：文件名就是裸 64 位小写 sha256，两级分片取前 2/后 2 位。

安全边界不新写一套：逻辑路径校验、逐组件重解析点审计、同卷暂存 + `os.replace` 发布
全部复用 :mod:`arca_wiki.fsops`（本模块只是「Page 对象区」这一层语义）。

同 Page 同 sha 幂等：对象已在位时 `put`/`put_stream` 是 no-op（不重写、不重新暂存）。
"在位"按**写路径**审计（普通文件、非重解析点、`st_nlink==1`）；**内容是否符合地址**由
:func:`probe` / :func:`verify` 判——`probe` 报 `ok=False`（在位但坏了）时，调用方用
`overwrite=True` 重写（自愈）。`put` 自身不做全量回读，避免每次写入都白读一遍。
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass
from typing import BinaryIO, Iterable

from ... import fsops
from . import layout

#: 对象字节与地址（文件名）不符：读出来才发现坏了
E_OBJECT_DIGEST_MISMATCH = "E_OBJECT_DIGEST_MISMATCH"
#: 读到的对象字节与地址不符（或来源被替换）
E_OBJECT_CORRUPT = "E_OBJECT_CORRUPT"

#: 流式读写块大小（1 MiB，与 fsops.read_guarded 同口径）
DEFAULT_CHUNK = 1 << 20

#: 对象名 = 裸 64 位小写十六进制（内容寻址，不接受其它形态）
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

#: 两级分片的每段长度与字符集
_SHARD_RE = re.compile(r"^[0-9a-f]{2}$")


@dataclass(frozen=True)
class ObjectRef:
    """对象区里实际存在的一份字节（`inventory` 的一项）。"""

    page: str
    sha256: str
    size: int
    relative: str


@dataclass(frozen=True)
class PutResult:
    """`put` / `put_stream` 的结果。`published=False` 表示幂等命中（本就存在）。"""

    page: str
    sha256: str
    size: int
    relative: str
    published: bool


@dataclass(frozen=True)
class VerifyResult:
    """`verify` 的结论（M1-D 的完整性判定会直接消费它）。"""

    page: str
    sha256: str
    present: bool
    ok: bool
    size: int = 0
    reason: str = ""


@dataclass(frozen=True)
class ProbeResult:
    """`probe` 的结论：写路径语义下的「在位」判定。

    - `present`：落点存在**一份普通文件**（非目录、非重解析点、`st_nlink==1`）；
    - `ok`：在位且**内容 sha 与地址一致**（`present=True, ok=False` = 在位但坏了，应重写）。
    """

    page: str
    sha256: str
    present: bool
    ok: bool
    size: int = 0


# ---------------------------------------------------------------------------
# 路径
# ---------------------------------------------------------------------------


def check_sha256(value: object) -> str:
    """对象地址校验：裸 64 位小写十六进制，否则直接拒绝（fail-closed）。"""

    if not isinstance(value, str) or not SHA256_RE.match(value):
        raise fsops.PathGuardError(
            fsops.E_PATH_INVALID,
            f"对象摘要必须是裸 64 位小写十六进制：{value!r}",
            str(value),
        )
    return value


def objects_rel(page_rel: str) -> str:
    """某 Page 的对象区相对路径（`<page>/files/objects`）。"""

    return layout.objects_dir_rel(page_rel)


def _root_ref(root: str | os.PathLike[str]) -> str:
    """把调用方给的根（`str` / `Path`）规范成 fsops 接受的字符串形态。"""

    return fsops.strip_long_prefix(str(root))


def object_rel(page_rel: str, sha256: str) -> str:
    """某 Page 内一份对象相对路径：`<page>/files/objects/ab/cd/<sha256>`。"""

    check_sha256(sha256)
    return fsops.join_relative(
        objects_rel(page_rel), sha256[:2], sha256[2:4], sha256
    )


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------


def exists(root: str, page: str, sha256: str) -> bool:
    """对象是否在位（只看目录项，不读字节；内容对不对由 `verify` 判）。"""

    info = fsops.stat_guarded(_root_ref(root), object_rel(page, sha256))
    return info is not None


def get(root: str, page: str, sha256: str, *, max_bytes: int | None = None) -> bytes:
    """读一份对象字节，并**复核内容寻址**（读到的字节 sha 必须等于地址）。"""

    relative = object_rel(page, sha256)
    payload = fsops.read_guarded(_root_ref(root), relative, max_bytes=max_bytes)
    actual = hashlib.sha256(payload.data).hexdigest()
    if actual != sha256:
        raise fsops.PathGuardError(
            E_OBJECT_CORRUPT,
            f"对象字节与地址不符（地址 {sha256[:12]}…，实际 {actual[:12]}…）：{relative}",
            relative,
        )
    return payload.data


def verify(root: str, page: str, sha256: str) -> VerifyResult:
    """完整性判定：`present`（在位否）与 `ok`（字节 sha 对得上否）。

    `reason`：`""`（正常）/ `missing`（不在位）/ `sha_mismatch`（在位但内容不符）。
    路径防护类错误（逃逸/重解析点/云占位）**不吞**——那不是「对象不存在」，是环境问题。
    """

    check_sha256(sha256)
    try:
        payload = get(root, page, sha256)
    except fsops.PathGuardError as exc:
        if exc.code == fsops.E_PATH_MISSING:
            return VerifyResult(page=page, sha256=sha256, present=False, ok=False, reason="missing")
        if exc.code == E_OBJECT_CORRUPT:
            size = 0
            try:
                info = fsops.stat_guarded(_root_ref(root), object_rel(page, sha256))
            except fsops.PathGuardError:  # pragma: no cover - 刚读过，极端并发
                info = None
            if info is not None:
                size = int(info.st_size)
            return VerifyResult(
                page=page, sha256=sha256, present=True, ok=False, size=size, reason="sha_mismatch"
            )
        raise
    return VerifyResult(page=page, sha256=sha256, present=True, ok=True, size=len(payload))


def probe(root: str, page: str, sha256: str) -> ProbeResult:
    """**写路径语义**的「对象在位」探测（`save_space` 双写的 no-op 判定）。

    与 :func:`exists`（读路径 `stat_guarded`）的差别就是本函数存在的理由：

    - 末段必须是**普通文件**、非重解析点、`st_nlink == 1`（否则抛 `PathGuardError`，
      与 `put` 的写路径审计同口径——硬链接 = 字节被共享，重解析点 = 可能写穿边界）；
    - 在位还必须**内容对得上**：读出来重算 sha，`ok=False` 表示「在位但坏了」，
      调用方应带 `overwrite=True` 重写（自愈）。
    """

    check_sha256(sha256)
    root = _root_ref(root)
    relative = object_rel(page, sha256)
    guard = fsops.resolve_inside(
        root, relative, writing=True, expect="file", may_be_missing=True
    )
    if guard.stat is None:
        return ProbeResult(page=page, sha256=sha256, present=False, ok=False)
    try:
        payload = get(root, page, sha256)
    except fsops.PathGuardError as exc:
        if exc.code == E_OBJECT_CORRUPT:
            return ProbeResult(
                page=page,
                sha256=sha256,
                present=True,
                ok=False,
                size=int(getattr(guard.stat, "st_size", 0) or 0),
            )
        raise
    return ProbeResult(page=page, sha256=sha256, present=True, ok=True, size=len(payload))


def inventory(root: str, page: str) -> tuple[ObjectRef, ...]:
    """列出该 Page 对象区里的全部对象（按 `ab/` `cd/` 两级分片枚举）。

    只认形状合法的条目（两级 2 位十六进制目录 + 64 位十六进制文件名且前缀对得上）；
    链接、暂存残片、`.stage-*` 一律不算对象（**不猜**）。
    """

    base = objects_rel(page)
    try:
        guard = fsops.resolve_inside(_root_ref(root), base, expect="dir")
    except fsops.PathGuardError as exc:
        if exc.code == fsops.E_PATH_MISSING:
            return ()
        raise
    found: list[ObjectRef] = []
    for level_one in fsops.iter_children(guard.path):
        if not level_one.is_dir(follow_symlinks=False) or not _SHARD_RE.match(level_one.name):
            continue
        for level_two in fsops.iter_children(level_one.path):
            if not level_two.is_dir(follow_symlinks=False) or not _SHARD_RE.match(level_two.name):
                continue
            prefix = level_one.name + level_two.name
            for item in fsops.iter_children(level_two.path):
                if not item.is_file(follow_symlinks=False):
                    continue
                if not SHA256_RE.match(item.name) or not item.name.startswith(prefix):
                    continue
                found.append(
                    ObjectRef(
                        page=page,
                        sha256=item.name,
                        size=int(item.stat(follow_symlinks=False).st_size),
                        relative=object_rel(page, item.name),
                    )
                )
    return tuple(found)


# ---------------------------------------------------------------------------
# 写入（同卷暂存 → 原子发布；同 Page 同 sha 幂等）
# ---------------------------------------------------------------------------


def put(
    root: str,
    page: str,
    data: bytes,
    *,
    sha256: str | None = None,
    overwrite: bool = False,
) -> PutResult:
    """写入一段字节。`sha256` 给定时用于**校验**（不符即拒写、不留残片）。

    `overwrite=True`：跳过幂等快路径，**总是重写**（自愈「在位但内容不符」的对象）；
    目标落点仍走写路径审计（硬链接/重解析点照样拒）。
    """

    payload = bytes(data)
    return _put_blocks(root, page, [payload], sha256=sha256, overwrite=overwrite)


def put_stream(
    root: str,
    page: str,
    source: BinaryIO,
    *,
    sha256: str | None = None,
    chunk: int = DEFAULT_CHUNK,
    overwrite: bool = False,
) -> PutResult:
    """流式写入（边读边算 sha）——大文件不经内存整块。

    顺序保证：**先把字节写进同卷暂存，算完 sha 再发布到 `ab/cd/<sha>`**，
    所以任何中途失败都不会在对象区留下半份对象（暂存残片由本函数清理）。
    """

    def blocks():
        while True:
            block = source.read(chunk)
            if not block:
                return
            yield block

    return _put_blocks(root, page, blocks(), sha256=sha256, overwrite=overwrite)


def _put_blocks(
    root: str,
    page: str,
    blocks: Iterable[bytes],
    *,
    sha256: str | None = None,
    overwrite: bool = False,
) -> PutResult:
    """`put` / `put_stream` 的共同实现：逐块写暂存 + 边算 sha + 幂等 + 原子发布。"""

    expected = None if sha256 is None else check_sha256(sha256)
    root = _root_ref(root)
    if expected is not None:
        # 写路径审计（硬链接/重解析点/目录占位在这里就拒），顺带做幂等快路径
        info = _audit_target(root, object_rel(page, expected))
        if info is not None and not overwrite:
            return PutResult(
                page=page,
                sha256=expected,
                size=int(info.st_size),
                relative=object_rel(page, expected),
                published=False,
            )

    staging_dir = _ensure_objects_root(root, page)
    staging, handle = fsops.open_staging(staging_dir, prefix=".stage")
    digest = hashlib.sha256()
    size = 0
    try:
        for block in blocks:
            digest.update(block)
            size += len(block)
            handle.write(block)
    except BaseException:
        try:
            handle.close()
        finally:
            fsops.remove_file(staging)
        raise
    fsops.finish_staging(handle)

    actual = digest.hexdigest()
    if expected is not None and actual != expected:
        fsops.remove_file(staging)
        raise fsops.PathGuardError(
            E_OBJECT_DIGEST_MISMATCH,
            f"写入字节与声明摘要不符（声明 {expected[:12]}…，实际 {actual[:12]}…）：page={page}",
            staging,
        )

    relative = object_rel(page, actual)
    try:
        if not overwrite and _audit_target(root, relative) is not None:
            fsops.remove_file(staging)  # 幂等命中：已有一模一样的字节
            return PutResult(page=page, sha256=actual, size=size, relative=relative, published=False)
        _publish_object(root, relative, staging)
    except BaseException:
        fsops.remove_file(staging)
        raise
    return PutResult(page=page, sha256=actual, size=size, relative=relative, published=True)


def copy_out(root: str, page: str, sha256: str, destination: str | os.PathLike[str]) -> str:
    """把一份对象字节**原样**导出到对象区之外（导出先校验内容寻址）。"""

    data = get(root, page, sha256)
    target = str(destination)
    fsops.atomic_write(target, data)
    return target


# ---------------------------------------------------------------------------
# 内部
# ---------------------------------------------------------------------------


def _audit_target(root: str, relative: str) -> "os.stat_result | None":
    """**写路径**审计对象落点：返回 stat（不存在为 None）。

    与 `stat_guarded`（读路径）的差别：硬链接、重解析点一律拒绝——对象的字节必须
    单一所有者，硬链接等于把字节共享出去（去重/写穿都是违约）。
    """

    guard = fsops.resolve_inside(
        root, relative, writing=True, expect="any", may_be_missing=True
    )
    return guard.stat


def _ensure_objects_root(root: str, page: str) -> str:
    """确保对象区目录存在并通过写路径审计；返回物理 API 路径（暂存就放这里）。"""
    relative = objects_rel(page)
    guard = fsops.resolve_inside(root, relative, writing=True, expect="any", may_be_missing=True)
    fsops.ensure_dir(guard.path)
    # 目录建好后重新审计一次（新建的中间目录也要过重解析点检查）
    guard = fsops.resolve_inside(root, relative, writing=True, expect="dir")
    return guard.path


def _publish_object(root: str, relative: str, staging: str) -> None:
    """把暂存文件发布到对象的最终落点（建分片父目录 → 再审计 → 同卷 `os.replace`）。"""

    guard = fsops.resolve_inside(root, relative, writing=True, expect="any", may_be_missing=True)
    parent = os.path.dirname(guard.path) or "."
    try:
        os.makedirs(fsops.to_api_path(parent), exist_ok=True)
    except OSError as exc:
        raise fsops.PathGuardError(
            fsops.E_PATH_INVALID, f"对象分片目录不可建：{parent}（{exc}）", parent
        ) from exc
    guard = fsops.resolve_inside(root, relative, writing=True, expect="any", may_be_missing=True)
    fsops.publish_staged(staging, guard.path)


__all__ = [
    "DEFAULT_CHUNK",
    "E_OBJECT_CORRUPT",
    "E_OBJECT_DIGEST_MISMATCH",
    "ObjectRef",
    "ProbeResult",
    "PutResult",
    "VerifyResult",
    "check_sha256",
    "copy_out",
    "exists",
    "get",
    "inventory",
    "object_rel",
    "objects_rel",
    "probe",
    "put",
    "put_stream",
    "verify",
]
