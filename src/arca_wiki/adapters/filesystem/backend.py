"""本地目录后端的操作映射（契约 §10）、合法性检查（§11）与手工编辑处置（§12.1）。

本模块是「物理事实 → core 记录」的唯一翻译层，三件事各自独立可测：

1. **能力声明**（`inspect`）：诚实到「做不到就说做不到」——本地开放目录给不出
   `atomic`（要卷快照），也给不出条件写（要证明没有外部写者）。
2. **读取**（`load_space`）：整棵树 → `SpaceModel` + 诊断/报告。手工编辑不是操作日志，
   所以这里只按身份比较**当前状态**；有基线时才额外报「移动/缺失」。
3. **写入**（`save_space`）：全量物化。当前只落 §12.2 的骨架——独占写窗口检测、
   暂存-发布两阶段、同卷校验；`operation_id`/恢复日志留 与 store 结合时升级。

**不做的事**（越界即违约）：

- 不按名字选赢家：两个目录带同一 PageId → `model=None`，列出全部位置
  （契约 §12.1 第 2 行）。
- 不把「扫描不到」当删除：缺失只报告 + 列出入向引用，不传播删除（第 5 行）。
- 不按大小/同名/同哈希猜 FileId：manifest 没登记的字节就是未登记（第 4 行）。
- 不静默丢弃声明外语法：`convert_markdown` 的 degradations 全部进 notices。

"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, replace
from typing import Any, Callable, Mapping, Sequence

from ...core.content import ast
from ...core.content.file import FileRecord, STORAGE_OBJECTS
from ...core.content.page import PROFILE_PLAIN, PROFILE_RICH, PageRecord
from ...core.content.relation import KIND_FILE, KIND_PAGE, parse_reference
from ...core.errors import Violation
from ...core.identity.ids import is_valid_id
from ...core.space import model as space_model
from ...core.space.invariants import validate_space
from ... import fsops
from ... import integrity as integrity_mod
from . import catalog as catalog_mod
from . import consistency, layout, page_baseline
from . import folds as folds_mod
from . import objects as objects_mod
from .errors import (
    STATUS_INDETERMINATE,
    WRITE_INDETERMINATE,
    AdapterRejected,
    LoadResult,
    Notice,
    SaveResult,
    StructureError,
    notice,
    violation,
)

ADAPTER_KIND = "local-directory"

#: 受管范围：这些相对路径归适配器管（其余条目一律不删、不当结构）
MANAGED_ENTRIES = (
    layout.SPACE_DIR,
    layout.PAGE_META_NAME,
    layout.PLAIN_BODY_NAME,
    layout.RICH_BODY_NAME,
    layout.FILES_DIR,
)

#: 读取面（契约 Adapter §1 声明的**接口面**）——接口存在 ≠ 当前可用，见下两段
READABLE_OPS: tuple[str, ...] = (
    "get_page",
    "read_content",
    "get_file",
    "list_child_pages",
    "list_files",
    "list_relations",
    "list_aliases",
    "export_snapshot",
    "resolve_link",
    "resolve_alias",
    "inspect",
)

#: 本批**真的实现了**的读取能力：整树读取族 + 链接解析 + 元信息/能力查询。
#: `load_space` 一次给全页/正文/文件清单/关系/别名，所以「整树族」是可用事实；
#: 而**按 ID 粒度**的单项读取（get_page/read_content/get_file/list_*）还没有入口。
READABLE_IMPLEMENTED: tuple[str, ...] = (
    "inspect",
    "load_space",
    "resolve_link",
    "space_meta_of",
    # 命令层把「整树读取」拆成按 ID 的单项入口（page get / read / file list…），
    # 这些能力由同一份 load_space 事实支撑，故在此如实升级为已实现。
    "get_page",
    "read_content",
    "get_file",
    "list_child_pages",
    "list_files",
    "list_relations",
    "list_aliases",
    "export_snapshot",
)

#: 声明了接口但**尚未实现**的。
READABLE_PLANNED: tuple[str, ...] = (
    "resolve_alias",
)

#: 写入面
LOGICAL_WRITE_OPS: tuple[str, ...] = (
    "create_page",
    "move_page",
    "reorder_pages",
    "write_content",
    "put_file",
    "promote_file",
    "export_snapshot",
)

#: 发布优先级（越小越先发布）：先字节，再清单，最后结构索引
_PUBLISH_ORDER = {
    layout.FILES_MANIFEST_NAME: 2,
    layout.PLAIN_BODY_NAME: 3,
    layout.RICH_BODY_NAME: 3,
    layout.PAGE_META_NAME: 4,
    layout.RELATIONS_NAME: 5,
    layout.ALIASES_NAME: 5,
    layout.SPACE_META_NAME: 6,
}


# ---------------------------------------------------------------------------
# 能力声明（契约 Adapter §1）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AdapterCapability:
    """`inspect(space_ref)` 的返回。接口存在不等于当前可用——按实际卷/部署声明。"""

    kind: str = ADAPTER_KIND
    space_ref: str = ""
    usable: bool = False
    has_space_meta: bool = False
    space_id: str = ""
    space_id_valid: bool = True
    managed_scope: tuple[str, ...] = MANAGED_ENTRIES
    readable: tuple[str, ...] = READABLE_OPS
    readable_implemented: tuple[str, ...] = READABLE_IMPLEMENTED
    readable_planned: tuple[str, ...] = READABLE_PLANNED
    writable: tuple[str, ...] = ()
    logical_write_ops: tuple[str, ...] = LOGICAL_WRITE_OPS
    content_profiles: tuple[str, ...] = (PROFILE_PLAIN, PROFILE_RICH)
    block_anchors: Mapping[str, bool] | None = None
    consistency: Mapping[str, object] | None = None
    conditional_write: str = "unsupported"
    atomic_commit_scope: str = ""
    byte_limits: Mapping[str, object] | None = None
    preconditions: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "space_ref": self.space_ref,
            "usable": self.usable,
            "has_space_meta": self.has_space_meta,
            "space_id": self.space_id,
            "space_id_valid": self.space_id_valid,
            "managed_scope": list(self.managed_scope),
            "readable": list(self.readable),
            "readable_implemented": list(self.readable_implemented),
            "readable_planned": list(self.readable_planned),
            "writable": list(self.writable),
            "logical_write_ops": list(self.logical_write_ops),
            "content_profiles": list(self.content_profiles),
            "block_anchors": dict(self.block_anchors or {}),
            "consistency": dict(self.consistency or {}),
            "conditional_write": self.conditional_write,
            "atomic_commit_scope": self.atomic_commit_scope,
            "byte_limits": dict(self.byte_limits or {}),
            "preconditions": list(self.preconditions),
            "notes": list(self.notes),
        }

    def declares_observed(self) -> bool:
        level = (self.consistency or {}).get("observed")
        return level is not None and level is not False

    def supports_atomic(self) -> bool:
        return bool((self.consistency or {}).get("atomic"))


def inspect(space_ref: str) -> AdapterCapability:
    """声明本后端在**这个卷/这个目录**上的实际能力（不夸大）。- -7：`usable` 与 `verify` 同口径——`space.json` 里的 `space_id` 必须过
    `core.identity.ids` 校验（命名空间前缀 + 安全字符集）。非法 id 不算可用，
    诊断码 `invalid_space_id` 写进 `notes`（`space inspect` 依此报 `invalid`）。
    
  """

    root = fsops.strip_long_prefix(str(space_ref))
    exists = os.path.isdir(fsops.to_api_path(root))
    has_meta = False
    space_id = ""
    space_id_valid = True
    problems: list[str] = []
    if exists:
        try:
            meta = layout.read_space_meta(root)
            has_meta = True
            space_id = meta.space_id
            if not is_valid_id(space_id, "space"):
                space_id_valid = False
                problems.append(
                    f"invalid_space_id: {space_id!r} 不是合法 Space ID"
                    "（需 space_ 前缀 + 字母数字/下划线/连字符）"
                )
        except (StructureError, fsops.PathGuardError):
            has_meta = False
    return AdapterCapability(
        space_ref=root,
        usable=bool(exists and has_meta and space_id_valid),
        has_space_meta=has_meta,
        space_id=space_id,
        space_id_valid=space_id_valid,
        writable=("save_space",),
        block_anchors={PROFILE_PLAIN: False, PROFILE_RICH: True},
        consistency=dict(consistency.CONSISTENCY_CAPABILITY),
        conditional_write="unsupported",
        atomic_commit_scope=(
            "单文件 os.replace（同卷）；整树不支持原子切换，外部文件浏览器可见中间态（契约 §12.2）"
        ),
        byte_limits={
            "segment_bytes": fsops.SEGMENT_MAX_BYTES,
            "path_soft_chars": fsops.PATH_SOFT_LIMIT,
            "path_hard_chars": fsops.PATH_HARD_LIMIT,
            "long_path_prefix": True,
            "file_bytes": None,
        },
        preconditions=(
            "Space 根目录已存在且含 .wiki/space.json（写入时由调用方显式初始化）",
            "暂存目录必须与 Space 同卷（跨卷 os.replace 必失败）",
            "读写全程走 paths 四段式防护：逻辑校验 → 逐组件重解析点审计 → 句柄身份复核 → 同卷发布",
        ),
        notes=(
            "atomic 不支持：需要单时刻只读卷快照（VSS/LVM/只读挂载）",
            "observed 有条件：调用方声明独占读窗口后仍需指纹未变 + 无受管写入",
            "open 目录默认等级 mixed：两轮哈希一致也不能排除中途改动再还原（契约 §12.3）",
            "逐文件校验默认走 .wiki/catalog.json 的 stat 命中：命中=当时算过的 sha256，"
            "不是无损证明（mtime 可伪造）；--deep / SA_DEEP_VERIFY=1 强制全量重哈希",
            "条件写（expected_space_revision）不支持：无法证明没有外部写者 → capability_unsupported",
            "readable 是契约 §1 的接口面；readable_implemented / readable_planned 才是实际可用性",
            "Plain 页的块锚点不承诺跨编辑稳定（core 契约 §1），Rich 页的 block.id 才是持久锚点",
            "当前只开放全量物化写入；逐命令 apply 与 operation_id/恢复日志后续落地",
            "Page 自持对象区（__files__/objects/ab/cd/<sha256>）由 save_space 对 storage=objects 的 "
            "File 双写；本轮读路径仍按 __files__/<path> 物化视图（按 storage 切换读取来源在 M1-B）",
            "对象区零跨页去重、不进 git；同 Page 同 sha 写入幂等（已在位即 no-op）",
            "云占位文件（OneDrive 等）读取前拒绝，不隐式触发下载",
            "Windows 不 fsync 目录（打不开目录句柄），崩溃语义依赖 NTFS 元数据日志",
            "部分发布失败按 indeterminate 语义回报（write_indeterminate + 已发布前缀清单），"
            "并在 .wiki/.incomplete-publish.json 留面包屑供下一次 load 报告混合态",
            *problems,
        ),
    )


# ---------------------------------------------------------------------------
# 基线（最近一次已确认的清单）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Baseline:
    """「最近一次已确认的 Space 清单」。有基线才做移动/缺失比较（§12.1 第 1 行）。"""

    model: Any
    page_paths: Mapping[str, str]
    file_paths: Mapping[str, str]

    @classmethod
    def of(cls, result: LoadResult) -> "Baseline":
        if result.model is None:
            raise AdapterRejected("invalid_tree", "不可用结果不能当基线（model=None）")
        return cls(
            model=result.model,
            page_paths=dict(result.page_paths),
            file_paths=dict(result.file_paths),
        )


# ---------------------------------------------------------------------------
# 读取
# ---------------------------------------------------------------------------


def load_space(
    root: str,
    *,
    baseline: Baseline | LoadResult | None = None,
    tracker: consistency.ConsistencyTracker | None = None,
    trusted_window: bool | None = None,
    verify_files: bool = True,
    deep: bool = False,
    catalog_write: bool = False,
    integrity: bool = False,
    allow_hardlinks: bool | Callable[[str], bool] = False,
) -> LoadResult:
    """扫描整棵树 → `LoadResult`。**默认只读**（契约 §12.1：「扫描默认只读」）。

        `verify_files`：`False` 跳过逐文件回读，`FileRecord.sha256/size` 取 manifest 声明。

        `deep`：强制逐文件重哈希，**忽略** stat 目录缓存（`--deep` /
        `SA_DEEP_VERIFY=1` 的落地端）。本次结果标 `file_verify.mode = full`。

        `catalog_write`：本轮结束后把校验结果写回 `.wiki/catalog.json`（**默认关**——
        保持「扫描默认只读」这条契约字面成立）。产品层（arca）在自己的读路径上传 `True`；
        目录内容不变时不会写盘（暖目录上的只读扫描仍然一个字节都不改）。

        1.0.1：`verify_files=True` 时还把页面正文的逻辑摘要与 `.wiki/page-baseline.json`
        比对，结果进 `LoadResult.page_verify` 与 `page_body_drift` 等 notices。基线是**期望
        声明**（只由 `save_space` 背书），本函数**永远不写它**——读路径不能把自己的观测
        升格成预期，否则「读一次就把篡改吸收掉」。`deep` 不改变本项结论（正文本来就全读）。

        `integrity`：额外产出完整性判定（`complete/history-only/not_fetched/broken` 按页汇总 +
        不完整明细），进 `LoadResult.integrity`。复用逐文件校验已经拿到的字节观测
        （不重复读；`verify_files=False` 时不产出）。`aw verify` 用它做回执。

        `allow_hardlinks`：显式放行对象区里的字节共享形态（`st_nlink > 1`）。默认 `False` 维持
        零去重语义（硬链接对象判 `file_hardlink_target` 违约）；可传 `bool`（全树统一）或
        `Callable[[page_rel], bool]`（混布 Space 按页判定）。承载层不读业务配置，模式判定由
        调用方（arca）做。

    """

    space_ref = fsops.strip_long_prefix(str(root))
    if tracker is None:
        tracker = consistency.ConsistencyTracker(
            space_ref, trusted_window=bool(trusted_window)
        )
    elif trusted_window is not None:
        tracker.trusted_window = bool(trusted_window)
    catalog = catalog_mod.load_catalog(space_ref) if verify_files else None
    counters = {"hits": 0, "hashed": 0}
    touched: set[str] = set()
    outcomes: dict[str, integrity_mod.ProbeOutcome] = {}
    window = tracker.begin_read()
    try:
        result = _load(
            space_ref,
            _as_baseline(baseline),
            verify_files=verify_files,
            catalog=catalog,
            use_catalog=verify_files and not deep,
            counters=counters,
            touched=touched,
            outcomes=outcomes,
            allow_hardlinks=allow_hardlinks,
        )
    finally:
        outcome = tracker.end_read(window)
    if verify_files:
        mode = "full" if deep or not counters["hits"] else "catalog"
        summary = catalog.summary(
            mode=mode, hits=counters["hits"], hashed=counters["hashed"], touched=touched
        )
        summary["deep"] = deep
        if catalog_write:
            summary["catalog_write"] = catalog_mod.write_catalog(space_ref, catalog)
    else:
        summary = {
            "mode": "skipped",
            "hits": 0,
            "hashed": 0,
            "catalog": "unused",
            "hash_at": {"oldest": None, "newest": None},
            "note": "只读视图跳过逐文件回读（读侧降档）",
            "deep": deep,
        }

    # 1.0.1：页面正文基线比对（期望声明，读路径不刷新它）。
    # 正文在 load 时本来就要读全，摘要用逻辑正文算，零额外 I/O；`--deep` 不改变本项结论。
    page_summary: dict[str, Any] | None = None
    if verify_files and result.model is not None:
        stored = page_baseline.load_baseline(space_ref)
        drift_notices, page_summary = page_baseline.compare(
            stored, result.model, result.page_paths
        )
        result = replace(result, notices=tuple(result.notices) + drift_notices)
    integrity_payload = None
    integrity_violations: list[Violation] = []
    if integrity and verify_files and result.model is not None:
        integrity_payload, integrity_violations = _integrity_report(space_ref, result, outcomes)
    violations_out: list[Violation] = list(result.violations) + integrity_violations
    if integrity_payload is not None:
        # history-only（字节已折叠，见 __files__/folds.json）不是损坏：verify 不应把对应的
        # `file_missing` 当作 error 洗回来。broken/missing（无 fold 背书）保持原样。
        history_ids = {
            item["file_id"]
            for page in integrity_payload.get("pages", [])
            for item in page.get("history_only", [])
        }
        if history_ids:
            violations_out = [
                item
                for item in violations_out
                if not (item.code == "file_missing" and item.object_id in history_ids)
            ]
    return replace(
        result,
        consistency=outcome.level,
        consistency_reason=outcome.reason,
        file_verify=summary,
        page_verify=page_summary,
        integrity=integrity_payload,
        violations=tuple(violations_out),
    )


def load_space_model(root: str, **kwargs: Any) -> Any:
    """`load_space` 的严格版：不可用 / 上次受管写入未闭合就拒绝，否则返回模型。-N8 裁定：严格入口的语义是「我保证拿到的模型没有未完成发布」——
        `.wiki/.incomplete-publish.json` 在场即拒（回执码 `invalid_tree`，**indeterminate**
        语义：磁盘可能是混合态，不能按号重试）。成功的一次 `save_space` 会清掉面包屑。
        
    """

    space_ref = fsops.strip_long_prefix(str(root))
    result = load_space(space_ref, **kwargs)
    if result.model is None or result.errors:
        detail = "; ".join(f"{item.code}: {item.message}" for item in result.errors[:5])
        raise AdapterRejected(
            "invalid_tree",
            f"物理树不可用（{len(result.errors)} 条结构错误）：{detail}",
            hints=tuple(item.message for item in result.notices[:3]),
        )
    mixed = [item for item in result.notices if item.code == "post_publish_mixed_state"]
    if mixed:
        raise AdapterRejected(
            "invalid_tree",
            f"严格入口拒绝：上次受管写入未闭合（{breadcrumb_rel()} 在场），磁盘可能是混合态",
            hints=(
                mixed[0].message,
                f"核对物理树后删除 {breadcrumb_rel()}，或成功执行一次 save 以清除面包屑",
            ),
            status=STATUS_INDETERMINATE,
        )
    return result.model


# ---------------------------------------------------------------------------
# 按类型检索
# ---------------------------------------------------------------------------

#: 「按 schema 找卡」时视为 JSON 载体的 media_type（`+json` 后缀另按形态判）
JSON_MEDIA_TYPES: frozenset[str] = frozenset({"application/json", "text/json"})


def _is_json_media(media_type: str) -> bool:
    value = (media_type or "").strip().lower()
    return value in JSON_MEDIA_TYPES or value.endswith("+json")


def _media_matches(actual: str, wanted: str) -> bool:
    """media_type 过滤：精确匹配，或 `type/*` 通配子类型。"""

    if actual == wanted:
        return True
    if wanted.endswith("/*"):
        return actual.split("/", 1)[0] == wanted[:-2]
    return False


def list_files(
    root: str,
    model: Any,
    file_paths: Mapping[str, str],
    *,
    media_type: str | None = None,
    schema: str | None = None,
    owner_page_id: str | None = None,
) -> tuple[FileRecord, ...]:
    """按类型检索文件（R4：lint 按类型找卡，不全量扫）。

    - `media_type`：manifest 的 `media_type` 精确匹配或 `type/*` 通配（大小写敏感，
      与 manifest 声明同口径）；
    - `schema`：读取 JSON 载体（`application/json` / `*+json`）的**顶层 `schema` 字段**并
      比对（卡文件如 `__files__/session.json` 的 `arca.session/1`）；非 JSON 文件不参与；
      候选文件不可读 / JSON 非法即 `AdapterRejected`（lint 不接受「读不出就当没有」）；
    - `owner_page_id`：只列某页拥有的文件（与 `file list --page` 同口径）。
    """

    selected: list[FileRecord] = []
    for file_id in sorted(model.files):
        record = model.files[file_id]
        if owner_page_id is not None and record.owner_page_id != owner_page_id:
            continue
        if media_type is not None and not _media_matches(record.media_type, media_type):
            continue
        if schema is not None:
            if not _is_json_media(record.media_type):
                continue
            relative = file_paths.get(file_id, "")
            if not relative:
                raise AdapterRejected(
                    "invalid_tree",
                    f"文件没有物理绑定，无法按 schema 检索：{file_id}",
                    object_id=file_id,
                )
            payload = layout.read_bytes_required(root, relative, subject=file_id)
            try:
                data = json.loads(payload.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise AdapterRejected(
                    "invalid_tree",
                    f"按 schema 检索时 JSON 无法解析：{relative}（{exc}）",
                    object_id=file_id,
                ) from exc
            if not isinstance(data, Mapping) or data.get("schema") != schema:
                continue
        selected.append(record)
    return tuple(selected)


def _check_expected_sha256(space_ref: str, expected: Mapping[str, str]) -> list[str]:
    """逐个复核「目标当前字节」的 sha256（R2 条件写；返回不符项，空 = 全部成立）。"""

    conflicts: list[str] = []
    for relative, wanted in sorted(expected.items()):
        try:
            current = fsops.sha256_if_exists(space_ref, relative)
        except fsops.PathGuardError as exc:
            conflicts.append(f"{relative}: {exc.code}")
            continue
        if wanted == fsops.MATCH_ABSENT:
            if current is not None:
                conflicts.append(f"{relative}: 期望不存在，实际 sha256 {current[:12]}…")
            continue
        if current != wanted:
            conflicts.append(
                f"{relative}: 期望 {wanted[:12]}…，实际 "
                f"{'<不存在>' if current is None else current[:12] + '…'}"
            )
    return conflicts


def _allows_hardlinks(
    value: bool | Callable[[str], bool], page_rel: str
) -> bool:
    """把 `allow_hardlinks` 的两种形态统一按页求值（bool 兼容旧调用）。"""

    if callable(value):
        return bool(value(page_rel))
    return bool(value)


def _as_baseline(value: Baseline | LoadResult | None) -> Baseline | None:
    if value is None or isinstance(value, Baseline):
        return value
    return Baseline.of(value)


def _load(
    space_ref: str,
    baseline: Baseline | None,
    *,
    verify_files: bool,
    catalog: catalog_mod.Catalog | None = None,
    use_catalog: bool = False,
    counters: dict[str, int] | None = None,
    touched: set[str] | None = None,
    outcomes: dict[str, "integrity_mod.ProbeOutcome"] | None = None,
    allow_hardlinks: bool | Callable[[str], bool] = False,
) -> LoadResult:
    violations: list[Violation] = []
    notices: list[Notice] = []
    page_paths: dict[str, str] = {}
    file_paths: dict[str, str] = {}

    try:
        meta = layout.read_space_meta(space_ref)
    except StructureError as exc:
        violations.append(exc.to_violation())
        return _result(space_ref, None, page_paths, file_paths, violations, notices)

    scan = layout.scan_page_dirs(space_ref)
    notices.extend(scan.notices)
    notices.extend(_breadcrumb_notices(space_ref))

    # --- 1. __page__.json（身份与元信息）--------------------------------------
    metas: dict[str, layout.PageMeta] = {}
    for page_dir in scan.page_dirs:
        try:
            metas[page_dir.relative] = layout.read_page_meta(space_ref, page_dir.relative)
        except StructureError as exc:
            violations.append(exc.to_violation())

    by_id: dict[str, list[str]] = {}
    for relative, page_meta in metas.items():
        by_id.setdefault(page_meta.page_id, []).append(relative)
    duplicates = {page_id: rels for page_id, rels in by_id.items() if len(rels) > 1}
    if duplicates:
        for page_id, rels in sorted(duplicates.items()):
            notices.append(
                notice(
                    "duplicate_page_id",
                    f"同一 PageId 出现在 {len(rels)} 个位置：{sorted(rels)}"
                    "（拒绝形成有效快照；只能显式复制并分配新 ID）",
                    page_id,
                )
            )
        notices.append(
            notice(
                "snapshot_refused",
                "存在重复身份，本次扫描不产出可用快照（契约 §12.1 第 2 行）",
                meta.space_id,
            )
        )
        return _result(space_ref, None, page_paths, file_paths, violations, notices)

    # 根页必须在根目录
    if "" not in metas:
        violations.append(
            violation(
                "root_page_missing",
                f"Space 根目录没有 {layout.PAGE_META_NAME}（根目录同时是挂载点和根 Page，契约 §3）",
                space_ref,
            )
        )

    # --- 2. 索引（parent 由物理位置派生）----------------------------------
    page_index = {relative: page_meta.page_id for relative, page_meta in metas.items()}
    if meta.root_page_id not in page_index.values():
        notices.append(
            notice(
                "root_page_mismatch",
                f"space.json 的 root_page_id={meta.root_page_id} 不在物理树中"
                f"（实际根目录页：{page_index.get('', '') or '<缺失>'}）",
                meta.root_page_id,
            )
        )

    file_index: dict[tuple[str, str], str] = {}
    file_records: dict[str, FileRecord] = {}
    dir_cache: dict[str, str] = {}
    for page_dir in scan.page_dirs:
        page_rel = page_dir.relative
        page_id = page_index.get(page_rel, "")
        try:
            entries, _ = layout.read_manifest(space_ref, page_rel)
        except StructureError as exc:
            violations.append(exc.to_violation())
            continue
        for entry in entries:
            space_rel = layout.space_relative_file_path(page_rel, entry.path)
            file_index[(page_rel, entry.path.replace("\\", "/"))] = entry.file_id
            if entry.uses_objects and entry.ref is None:
                # objects 条目不再有物化视图：物理路径指向 Page 自持对象
                file_paths[entry.file_id] = objects_mod.object_rel(page_rel, entry.sha256)
            else:
                file_paths[entry.file_id] = space_rel
        for record in _build_file_records(
            space_ref,
            page_rel,
            page_id,
            entries,
            violations,
            notices,
            verify_files=verify_files,
            catalog=catalog,
            use_catalog=use_catalog,
            counters=counters,
            touched=touched,
            dir_cache=dir_cache,
            outcomes=outcomes,
            allow_hardlinks=_allows_hardlinks(allow_hardlinks, page_rel),
        ):
            file_records[record.file_id] = record

    # --- 3. 正文 -----------------------------------------------------------------
    page_records = []
    for page_dir in scan.page_dirs:
        page_meta = metas.get(page_dir.relative)
        if page_meta is None:
            continue  # __page__.json 非法已在上面报过
        parent_rel = page_dir.parent_relative
        if parent_rel is None:
            parent_id = None
        elif parent_rel in metas:
            parent_id = metas[parent_rel].page_id
        else:
            parent_id = None
            violations.append(
                violation(
                    "page_parent_not_page",
                    f"页面目录的父目录不是页面目录（缺 __page__.json）：{parent_rel!r}；"
                    "父链断裂，该页按无父处理（不猜父）",
                    page_meta.page_id,
                )
            )
        try:
            body = layout.read_body(
                space_ref,
                page_dir.relative,
                page_meta.content_profile,
                page_id=page_meta.page_id,
                page_index=page_index,
                file_index=file_index,
            )
        except StructureError as exc:
            violations.append(exc.to_violation())
            body = None
        notices.extend([] if body is None else list(body.notices))
        if body is not None:
            violations.extend(body.violations)
        owned = tuple(
            entry.file_id
            for entry in _manifest_order(space_ref, page_dir.relative)
            if entry.file_id in file_records
        )
        content = "" if body is None else body.content
        record = PageRecord(
            page_id=page_meta.page_id,
            parent_id=parent_id,
            order=page_meta.order,
            title=page_meta.title,
            content_profile=page_meta.content_profile,
            content=content,
            file_ids=owned,
            aliases=page_meta.aliases,
            revision=_page_revision(page_meta, content, space_ref, page_dir.relative),
            generated=page_meta.generated,
        )
        for extra in page_meta.extras:
            notices.append(
                notice(
                    "page_meta_extra_field",
                    f"__page__.json 有契约外字段 {extra!r}：core 记录无对应位，下次 save 不会保留",
                    page_meta.page_id,
                )
            )
        page_records.append(record)
        page_paths[page_meta.page_id] = page_dir.relative

    generated_pages = sorted(record.page_id for record in page_records if record.generated)
    if generated_pages:
        notices.append(
            notice(
                "generated_pages",
                f"{len(generated_pages)} 个页带 generated 标记（生成视图）："
                f"{generated_pages[:5]}…；正文是投影/聚合产物，人改属改生成物",
                generated_pages[0],
            )
        )

    # --- 4. relations / aliases ---------------------------------------------------
    try:
        relations, _ = layout.read_relations(space_ref)
    except StructureError as exc:
        violations.append(exc.to_violation())
        relations = ()
    try:
        aliases, _ = layout.read_aliases(space_ref)
    except StructureError as exc:
        violations.append(exc.to_violation())
        aliases = ()

    # --- 5. 装配 + core 不变量 ---------------------------------------------------
    model = None
    if page_records:
        try:
            model = space_model.build_space(
                meta.space_id,
                meta.root_page_id,
                page_records,
                files=file_records.values(),
                relations=relations,
                aliases=aliases,
                revision=_space_revision(page_records, relations, aliases),
            )
        except ValueError as exc:  # build_space 只拒绝重复 ID（已单独报告）
            violations.append(violation("invalid_tree", f"聚合装配失败：{exc}", space_ref))
            model = None
    if model is not None:
        violations.extend(validate_space(model))

    # --- 6. 基线比较（移动 / 缺失；默认不动历史）---------------------------------
    if baseline is not None and model is not None:
        notices.extend(_compare_with_baseline(baseline, model, page_paths, file_paths))

    if model is not None:
        violations = _with_inbound_references(violations, model)

    return _result(space_ref, model, page_paths, file_paths, violations, notices)


def _with_inbound_references(
    violations: Sequence[Violation], model: Any
) -> list[Violation]:
    """给「缺失字节」类诊断补上入向引用清单（§12.1 第 5 行：报告缺失并列出谁在引用）。

    补在装配之后是因为入向引用要看到整棵树才能算准；这一层只加证据，不改判定。
    """

    enriched: list[Violation] = []
    for item in violations:
        if item.code == "file_missing" and item.object_id in model.files:
            refs = inbound_references(model, KIND_FILE, item.object_id)
            enriched.append(
                violation(
                    item.code,
                    f"{item.message}；入向引用 {list(refs)} 需人工处置（不传播删除）",
                    item.object_id,
                    severity=item.severity,
                )
            )
        elif item.code == "file_unregistered":
            enriched.append(item)
        else:
            enriched.append(item)
    return enriched


def _result(
    space_ref: str,
    model: Any,
    page_paths: Mapping[str, str],
    file_paths: Mapping[str, str],
    violations: Sequence[Violation],
    notices: Sequence[Notice],
) -> LoadResult:
    return LoadResult(
        space_ref=space_ref,
        model=model,
        page_paths=dict(page_paths),
        file_paths=dict(file_paths),
        violations=tuple(violations),
        notices=tuple(notices),
    )


def _integrity_report(
    space_ref: str,
    result: LoadResult,
    outcomes: Mapping[str, Any],
) -> tuple[dict[str, Any], list[Violation]]:
    """把「逐条字节观测」按 Page 汇总成完整性回执（`aw verify` 的 `integrity` 段落）。

    复用 `_build_file_records` 已经拿到的观测（`outcomes`：file_id → ProbeOutcome），
    **不重复读字节**。`reference-only` 单列，不计入 broken；summary 看
    `complete / history-only / not_fetched / broken` 四类（`not_fetched` = 未拉取的 LFS 指针，
    可恢复，不是损坏）。

    返回 `(payload, violations)`：`folds.json` 非法时该页判 broken 并追加 error 级诊断
    （fail-closed，不静默）。`history_only` 明细带 `fold_id`，说明因哪个锚点降级。
    """

    pages: list[dict[str, Any]] = []
    violations: list[Violation] = []
    tally = {
        integrity_mod.COMPLETE: 0,
        integrity_mod.HISTORY_ONLY: 0,
        integrity_mod.NOT_FETCHED: 0,
        integrity_mod.BROKEN: 0,
    }
    reference_only = 0
    for page_id in sorted(result.page_paths, key=lambda item: (result.page_paths[item], item)):
        page_rel = result.page_paths[page_id]
        try:
            entries, _ = layout.read_manifest(space_ref, page_rel)
        except (StructureError, fsops.PathGuardError) as exc:
            # manifest 本身不可读：_load 已把它报成结构错误；完整性段落按 broken 记。
            tally[integrity_mod.BROKEN] += 1
            pages.append(
                {
                    "page_id": page_id,
                    "path": page_rel,
                    "state": integrity_mod.BROKEN,
                    "reason": getattr(exc, "detail_code", None) or "manifest_unreadable",
                    "counts": {"entries": 0, **integrity_mod.empty_counts()},
                    "incomplete": [],
                    "history_only": [],
                    "not_fetched": [],
                }
            )
            continue
        try:
            anchors = tuple(
                fold.to_integrity_anchor()
                for fold in folds_mod.read_folds(space_ref, page_rel).entries
            )
        except (StructureError, fsops.PathGuardError) as exc:
            detail = getattr(exc, "detail_code", None) or "invalid_folds_manifest"
            violations.append(
                violation(detail, f"折叠锚点不可用：{page_rel}（{exc}）", page_id)
            )
            tally[integrity_mod.BROKEN] += 1
            pages.append(
                {
                    "page_id": page_id,
                    "path": page_rel,
                    "state": integrity_mod.BROKEN,
                    "reason": detail,
                    "counts": {"entries": 0, **integrity_mod.empty_counts()},
                    "incomplete": [],
                    "history_only": [],
                    "not_fetched": [],
                }
            )
            continue
        page_integrity = integrity_mod.judge(
            entries, lambda item: outcomes.get(item.file_id), folds=anchors
        )
        counts = page_integrity.counts()
        tally[page_integrity.state] = tally.get(page_integrity.state, 0) + 1
        reference_only += counts.get(integrity_mod.STATE_REFERENCE_ONLY, 0)
        pages.append(
            {
                "page_id": page_id,
                "path": page_rel,
                "state": page_integrity.state,
                "counts": {"entries": len(page_integrity.entries), **counts},
                "incomplete": [item.to_dict() for item in page_integrity.incomplete()],
                "history_only": [
                    item.to_dict()
                    for item in page_integrity.entries
                    if item.state == integrity_mod.STATE_HISTORY_ONLY
                ],
                "not_fetched": [
                    item.to_dict() for item in page_integrity.not_fetched()
                ],
            }
        )

    if tally[integrity_mod.BROKEN]:
        state = integrity_mod.BROKEN
    elif tally[integrity_mod.HISTORY_ONLY]:
        state = integrity_mod.HISTORY_ONLY
    elif tally[integrity_mod.NOT_FETCHED]:
        state = integrity_mod.NOT_FETCHED
    else:
        state = integrity_mod.COMPLETE

    not_fetched_entries = sum(len(page.get("not_fetched") or []) for page in pages)
    return {
        "state": state,
        "counts": {"pages": len(pages), **tally},
        "reference_only": reference_only,
        "not_fetched": not_fetched_entries,
        "hint": (
            f"检测到 {not_fetched_entries} 个未拉取的 LFS 指针对象：在工作区执行 `git lfs pull` "
            "拉取真实字节后重试（这不是损坏，不要删除对象路径）"
            if not_fetched_entries
            else ""
        ),
        "pages": pages,
    }, violations


def _manifest_order(space_ref: str, page_rel: str) -> tuple[layout.ManifestEntry, ...]:
    try:
        entries, _ = layout.read_manifest(space_ref, page_rel)
    except StructureError:
        return ()
    return entries


def _build_file_records(
    space_ref: str,
    page_rel: str,
    page_id: str,
    entries: Sequence[layout.ManifestEntry],
    violations: list[Violation],
    notices: list[Notice],
    *,
    verify_files: bool,
    catalog: catalog_mod.Catalog | None = None,
    use_catalog: bool = False,
    counters: dict[str, int] | None = None,
    touched: set[str] | None = None,
    dir_cache: dict[str, str] | None = None,
    outcomes: dict[str, "integrity_mod.ProbeOutcome"] | None = None,
    allow_hardlinks: bool = False,
) -> list[FileRecord]:
    """manifest 声明 vs 实际字节：不一致就报告，**不按大小/同名/同哈希推断 FileId**。：`use_catalog`（verify 且非 deep）时先 `stat`——`(size, mtime_ns)` 与目录一致
        就信任目录里的 sha256（计数 `hits`）；否则读字节重算并记回目录（计数 `hashed`）。
        `--deep` 传 `use_catalog=False`：全部重算，但仍刷新目录（修复过期条目）。

        M1-B 读路径：`storage=objects` 的条目**先读** Page 自持对象区；对象缺失但物化视图
        还在就回退读它并记 `legacy_blob_location`（供迁移定位，不静默）；两者都缺才报
        `file_missing`。`ref != None` 的条目是上游引用（`reference-only`），不读、不判坏。
        `outcomes` 非空时顺带记录每条条目的字节观测，供完整性判定复用（不重复读）。
        
    """

    built: list[FileRecord] = []
    listed = {entry.path.replace("\\", "/") for entry in entries}
    for entry in entries:
        space_rel = layout.space_relative_file_path(page_rel, entry.path)
        actual_sha = entry.sha256
        actual_size = entry.size
        reference_only = entry.ref is not None
        if verify_files and not reference_only:
            if entry.uses_objects:
                actual_sha, actual_size = _verify_object_entry(
                    space_ref,
                    page_rel,
                    entry,
                    violations,
                    notices,
                    catalog=catalog,
                    use_catalog=use_catalog,
                    counters=counters,
                    touched=touched,
                    dir_cache=dir_cache,
                    outcomes=outcomes,
                    allow_hardlinks=allow_hardlinks,
                )
            else:
                actual_sha, actual_size = _verify_text_entry(
                    space_ref,
                    entry,
                    space_rel,
                    violations,
                    catalog=catalog,
                    use_catalog=use_catalog,
                    counters=counters,
                    touched=touched,
                    dir_cache=dir_cache,
                    outcomes=outcomes,
                )
        elif verify_files and reference_only and outcomes is not None:
            # reference-only：字节不属于本 Page（M1-D 才校验上游），本片不判坏
            outcomes[entry.file_id] = integrity_mod.ProbeOutcome(
                present=False, matches=False, reason="upstream-reference"
            )
        if reference_only:
            locations: tuple[Mapping[str, str], ...] = ()
            locations_note = "reference-only（上游引用，字节不属于本 Page）"
        elif entry.uses_objects:
            # M2：objects 条目没有物化视图，locations 指向 Page 自持对象路径
            locations = (
                {"kind": "objects", "path": objects_mod.object_rel(page_rel, entry.sha256)},
            )
            locations_note = None
        else:
            locations = ({"kind": "local-files", "path": space_rel},)
            locations_note = None
        built.append(
            FileRecord(
                file_id=entry.file_id,
                owner_page_id=page_id,
                filename=entry.path.replace("\\", "/").split("/")[-1],
                media_type=entry.media_type,
                size=actual_size,
                sha256=actual_sha,
                locations=locations,
                locations_note=locations_note,
                revision=f"rev-{actual_sha[:16]}",
                # 存放域声明进模型；M1-B 读来源按 storage 走（objects 读对象区）
                storage=entry.storage,
                # 上游引用坐标原样进模型（回存时 render_space 必须保留，不得降级）
                ref=entry.ref,
                # manifest 逻辑名（对象条目无物化视图，靠它保住往返）
                path=entry.path,
            )
        )

    # __files__/ 里没被 manifest 登记的实际字节 → 报告（不推断归属）
    files_dir = layout.files_dir_rel(page_rel)
    if _dir_exists(space_ref, files_dir):
        try:
            children = fsops.iter_children(os.path.join(space_ref, files_dir))
        except fsops.PathGuardError:
            children = []
        for entry in children:
            if entry.name in (layout.FILES_MANIFEST_NAME, layout.FOLDS_NAME) or entry.name.startswith("."):
                continue
            if entry.is_dir(follow_symlinks=False):
                continue
            if entry.name not in listed:
                violations.append(
                    violation(
                        "file_unregistered",
                        f"{files_dir}/{entry.name} 未在 manifest 登记（不按大小/同名推断 FileId）",
                        page_id,
                    )
                )
    return built


def _verify_text_entry(
    space_ref: str,
    entry: layout.ManifestEntry,
    space_rel: str,
    violations: list[Violation],
    *,
    catalog: catalog_mod.Catalog | None = None,
    use_catalog: bool = False,
    counters: dict[str, int] | None = None,
    touched: set[str] | None = None,
    dir_cache: dict[str, str] | None = None,
    outcomes: dict[str, "integrity_mod.ProbeOutcome"] | None = None,
) -> tuple[str, int]:
    """`storage=text`：物化视图 `<page>/__files__/<path>` 即权威字节（v1 语义，行为不变）。"""

    actual_sha = entry.sha256
    actual_size = entry.size
    present = False
    reason = ""
    info = None
    reported = False
    try:
        info = fsops.stat_guarded(space_ref, space_rel, dir_cache=dir_cache)
    except fsops.PathGuardError as exc:
        code = "file_missing" if exc.code == fsops.E_PATH_MISSING else "file_bytes_unavailable"
        violations.append(
            violation(code, f"manifest 登记的字节不可用（{exc.code}）：{space_rel}", entry.file_id)
        )
        reported = True
        reason = "bytes_unavailable"
    if info is None and not reported:
        violations.append(
            violation(
                "file_missing",
                f"manifest 登记的字节不可用（{fsops.E_PATH_MISSING}）：{space_rel}",
                entry.file_id,
            )
        )
        reason = "missing"
    if info is not None:
        present = True
        cached_sha = (
            catalog.lookup(space_rel, info)
            if (use_catalog and catalog is not None)
            else None
        )
        if cached_sha is not None:
            actual_sha = cached_sha
            actual_size = int(info.st_size)
            if counters is not None:
                counters["hits"] += 1
            if touched is not None:
                touched.add(space_rel)
        else:
            try:
                payload = fsops.read_guarded(space_ref, space_rel)
            except fsops.PathGuardError as exc:
                code = (
                    "file_missing"
                    if exc.code == fsops.E_PATH_MISSING
                    else "file_bytes_unavailable"
                )
                violations.append(
                    violation(
                        code,
                        f"manifest 登记的字节不可用（{exc.code}）：{space_rel}",
                        entry.file_id,
                    )
                )
                present = False
                reason = "bytes_unavailable" if code == "file_bytes_unavailable" else "missing"
            else:
                actual_sha = hashlib.sha256(payload.data).hexdigest()
                actual_size = len(payload.data)
                if counters is not None:
                    counters["hashed"] += 1
                if catalog is not None:
                    _record_catalog_entry(
                        catalog, space_ref, space_rel, info, actual_sha, dir_cache, touched
                    )
        if present and (actual_sha != entry.sha256 or actual_size != entry.size):
            violations.append(
                violation(
                    "file_hash_mismatch",
                    f"manifest 与实际字节不符：{space_rel}"
                    f"（声明 {entry.sha256[:12]}/{entry.size}B，"
                    f"实际 {actual_sha[:12]}/{actual_size}B）",
                    entry.file_id,
                )
            )
            reason = "sha_mismatch"
    if outcomes is not None:
        outcomes[entry.file_id] = integrity_mod.ProbeOutcome(
            present=present,
            matches=present and actual_sha == entry.sha256 and actual_size == entry.size,
            reason=reason,
            size=actual_size if present else 0,
        )
    return actual_sha, actual_size


def _verify_object_entry(
    space_ref: str,
    page_rel: str,
    entry: layout.ManifestEntry,
    violations: list[Violation],
    notices: list[Notice],
    *,
    catalog: catalog_mod.Catalog | None = None,
    use_catalog: bool = False,
    counters: dict[str, int] | None = None,
    touched: set[str] | None = None,
    dir_cache: dict[str, str] | None = None,
    outcomes: dict[str, "integrity_mod.ProbeOutcome"] | None = None,
    allow_hardlinks: bool = False,
) -> tuple[str, int]:
    """`storage=objects`：**先读** Page 自持对象区；缺失时回退物化视图并记 notice。

    读数走 `objects.measure`（流式、常量内存），与 `objects.probe/verify` 同源。
    判定口径（不新增错误码语义）：

    - 对象在位且 sha 对得上 → 正常；
    - 对象在位但 sha 对不上 → `file_hash_mismatch`；
    - 对象是**未拉取的 LFS 指针** → 观测 `not_fetched`（不是损坏，不报 `file_missing`/
      `file_hash_mismatch`，也不回退物化视图——指针是对象的权威落点形态）；
    - 对象是**硬链接**且未放行（`allow_hardlinks=False`）→ `file_hardlink_target` 违约
      （`lfs-dedup` 的调用方传 `True` 时不报，仍按 sha 校验字节）；
    - 对象缺失、物化视图在 → 读物化视图 + `legacy_blob_location` notice（供 M4 迁移定位）；
    - 两者都缺 → `file_missing`。
    """

    actual_sha = entry.sha256
    actual_size = entry.size
    present = False
    matches = False
    reason = ""

    def finish(present_state: bool, match_state: bool, why: str) -> tuple[str, int]:
        if outcomes is not None:
            outcomes[entry.file_id] = integrity_mod.ProbeOutcome(
                present=present_state,
                matches=match_state,
                reason=why,
                size=actual_size if present_state else 0,
            )
        # P2-1：objects 条目的记录身份**取 manifest 声明值**（声明即真值）。
        # 实际字节与声明不符只作为 violation/outcome 上报，绝不把实际值写进 FileRecord
        # （否则「重新 load 后供原字节」会被 _resolve_blobs 以 sha 不符拒绝，自愈断路）。
        return entry.sha256, entry.size

    try:
        object_rel = objects_mod.object_rel(page_rel, entry.sha256)
    except fsops.PathGuardError as exc:
        # 纵深防御：manifest 层已 fail-closed 校验 sha256 形态（layout.read_manifest），
        # 但直接构造 ManifestEntry 的调用方仍可能喂畸形值——这里转成诊断而不是抛异常。
        violations.append(
            violation(
                "invalid_files_manifest",
                f"对象摘要形态非法（{exc.code}）：{entry.sha256!r}",
                entry.file_id,
            )
        )
        return finish(False, False, "invalid_sha256")

    # --- 1) 权威源：Page 自持对象区 -----------------------------------------
    try:
        info = fsops.stat_guarded(space_ref, object_rel, dir_cache=dir_cache)
    except fsops.PathGuardError as exc:
        code = "file_missing" if exc.code == fsops.E_PATH_MISSING else "file_bytes_unavailable"
        violations.append(
            violation(code, f"manifest 登记的对象字节不可用（{exc.code}）：{object_rel}", entry.file_id)
        )
        return finish(False, False, "bytes_unavailable" if code == "file_bytes_unavailable" else "missing")

    if info is not None:
        if info.st_nlink > 1 and not allow_hardlinks:
            # 先判「未拉取的指针」再判硬链接（P3-2）：硬链接的指针应报 not_fetched 而非违约
            try:
                objects_mod.measure(
                    space_ref, page_rel, entry.sha256, allow_hardlinks=False
                )
            except fsops.PathGuardError as exc:
                if exc.code == objects_mod.E_OBJECT_NOT_FETCHED:
                    return finish(False, False, objects_mod.REASON_NOT_FETCHED)
                if exc.code == fsops.E_HARDLINK_TARGET:
                    violations.append(
                        violation(
                            "file_hardlink_target",
                            f"对象是硬链接（st_nlink={info.st_nlink}），当前模式要求每页一份"
                            f"独立字节：{object_rel}",
                            entry.file_id,
                        )
                    )
                    return finish(True, False, "hardlink_target")
                # 其它路径防护错误（如 E_PATH_CHANGED / E_OFFLINE_PLACEHOLDER）不从这里
                # 逸出 `load_space`：与下方「正常 measure」分支同口径降级为 violation。
                code = (
                    "file_missing"
                    if exc.code == fsops.E_PATH_MISSING
                    else "file_bytes_unavailable"
                )
                violations.append(
                    violation(
                        code,
                        f"manifest 登记的对象字节不可用（{exc.code}）：{object_rel}",
                        entry.file_id,
                    )
                )
                return finish(
                    False, False, "bytes_unavailable" if code == "file_bytes_unavailable" else "missing"
                )
            # 极端竞态：stat 与 measure 之间 nlink 变了 → 继续按正常路径判定
        cached_sha = (
            catalog.lookup(object_rel, info)
            if (use_catalog and catalog is not None)
            else None
        )
        if cached_sha is not None:
            actual_sha = cached_sha
            actual_size = int(info.st_size)
            present = True
            if counters is not None:
                counters["hits"] += 1
            if touched is not None:
                touched.add(object_rel)
        else:
            try:
                ok, actual_sha, actual_size = objects_mod.measure(
                    space_ref,
                    page_rel,
                    entry.sha256,
                    allow_hardlinks=allow_hardlinks,
                )
            except fsops.PathGuardError as exc:
                if exc.code == objects_mod.E_OBJECT_NOT_FETCHED:
                    # 未拉取的 LFS 指针：本地不可用但可恢复，不是损坏，也不回退物化视图
                    return finish(False, False, objects_mod.REASON_NOT_FETCHED)
                if exc.code == fsops.E_HARDLINK_TARGET:
                    # 硬链接对象：零去重模式下违约（lfs-dedup 由调用方放行，不会走到这里）
                    violations.append(
                        violation(
                            "file_hardlink_target",
                            f"对象是硬链接（st_nlink>1），当前模式要求每页一份独立字节："
                            f"{object_rel}",
                            entry.file_id,
                        )
                    )
                    return finish(True, False, "hardlink_target")
                code = (
                    "file_missing"
                    if exc.code == fsops.E_PATH_MISSING
                    else "file_bytes_unavailable"
                )
                violations.append(
                    violation(
                        code,
                        f"manifest 登记的对象字节不可用（{exc.code}）：{object_rel}",
                        entry.file_id,
                    )
                )
                return finish(
                    False, False, "bytes_unavailable" if code == "file_bytes_unavailable" else "missing"
                )
            if ok:
                present = True
                if counters is not None:
                    counters["hashed"] += 1
                if catalog is not None:
                    _record_catalog_entry(
                        catalog, space_ref, object_rel, info, actual_sha, dir_cache, touched
                    )
            else:  # 统计与读取之间对象消失 → 视为缺失，走 legacy 回退
                actual_sha = entry.sha256
                actual_size = entry.size
                info = None

    if present:
        matches = actual_sha == entry.sha256 and actual_size == entry.size
        if not matches:
            violations.append(
                violation(
                    "file_hash_mismatch",
                    f"manifest 与实际对象字节不符：{object_rel}"
                    f"（声明 {entry.sha256[:12]}/{entry.size}B，"
                    f"实际 {actual_sha[:12]}/{actual_size}B）",
                    entry.file_id,
                )
            )
            reason = "sha_mismatch"
        return finish(True, matches, reason)

    # --- 2) legacy 回退：对象缺失但物化视图还在 ------------------------------
    legacy_rel = layout.space_relative_file_path(page_rel, entry.path)
    try:
        legacy_info = fsops.stat_guarded(space_ref, legacy_rel, dir_cache=dir_cache)
    except fsops.PathGuardError as exc:
        code = "file_missing" if exc.code == fsops.E_PATH_MISSING else "file_bytes_unavailable"
        violations.append(
            violation(
                code,
                f"对象与物化视图都不可用（{exc.code}）：{object_rel} / {legacy_rel}",
                entry.file_id,
            )
        )
        return finish(False, False, "bytes_unavailable" if code == "file_bytes_unavailable" else "missing")
    if legacy_info is None:
        violations.append(
            violation(
                "file_missing",
                f"manifest 登记的对象与物化视图都不可用（{fsops.E_PATH_MISSING}）："
                f"{object_rel} / {legacy_rel}",
                entry.file_id,
            )
        )
        return finish(False, False, "missing")

    notices.append(
        notice(
            "legacy_blob_location",
            f"对象缺失，从物化视图读取（供迁移定位）：{legacy_rel}",
            entry.file_id,
        )
    )
    try:
        payload = fsops.read_guarded(space_ref, legacy_rel)
    except fsops.PathGuardError as exc:
        code = "file_missing" if exc.code == fsops.E_PATH_MISSING else "file_bytes_unavailable"
        violations.append(
            violation(code, f"物化视图字节不可用（{exc.code}）：{legacy_rel}", entry.file_id)
        )
        return finish(False, False, "bytes_unavailable" if code == "file_bytes_unavailable" else "missing")
    actual_sha = hashlib.sha256(payload.data).hexdigest()
    actual_size = len(payload.data)
    if counters is not None:
        counters["hashed"] += 1
    if catalog is not None:
        _record_catalog_entry(
            catalog, space_ref, legacy_rel, legacy_info, actual_sha, dir_cache, touched
        )
    if actual_sha != entry.sha256 or actual_size != entry.size:
        violations.append(
            violation(
                "file_hash_mismatch",
                f"manifest 与实际物化视图字节不符：{legacy_rel}"
                f"（声明 {entry.sha256[:12]}/{entry.size}B，"
                f"实际 {actual_sha[:12]}/{actual_size}B）",
                entry.file_id,
            )
        )
        return finish(True, False, "sha_mismatch")
    return finish(True, True, "legacy_blob_location")


def _record_catalog_entry(
    catalog: catalog_mod.Catalog,
    space_ref: str,
    relative: str,
    before: os.stat_result | None,
    sha256: str,
    dir_cache: dict[str, str] | None,
    touched: set[str] | None,
) -> None:
    """把「刚算出的 sha256」绑到**读取之后**的 stat 上（本轮观察才配当缓存事实）。

    若读取期间文件又变了（`(size, mtime_ns)` 与读前不同），这条观察不记——下一轮
    会重新读并重算，宁慢勿错。
    """

    try:
        after = fsops.stat_guarded(space_ref, relative, dir_cache=dir_cache)
    except fsops.PathGuardError:
        return
    if after is None:
        return
    if before is not None and (
        int(after.st_size), int(getattr(after, "st_mtime_ns", 0))
    ) != (int(before.st_size), int(getattr(before, "st_mtime_ns", 0))):
        return
    catalog.record(relative, after, sha256)
    if touched is not None:
        touched.add(relative)


def _dir_exists(root: str, relative: str) -> bool:
    try:
        fsops.resolve_inside(root, relative, expect="dir")
    except fsops.PathGuardError:
        return False
    return True


def _page_revision(
    page_meta: layout.PageMeta, content: Any, space_ref: str, page_rel: str
) -> str:
    """Page 修订 = __page__.json + 正文权威 + files manifest 的规范摘要（契约 §9）。

    用**逻辑内容**而不是磁盘字节：CRLF 归一与 mtime 都不该改变逻辑修订（§9「mtime 只用于
    缓存，不作为逻辑版本」）。
    """

    digest = hashlib.sha256()
    digest.update(layout.dump_json(page_meta.to_dict()))
    digest.update(b"\0")
    if isinstance(content, ast.Document):
        digest.update(layout.dump_json(ast.document_to_dict(content)))
    else:
        digest.update(str(content).encode("utf-8"))
    try:
        entries, _ = layout.read_manifest(space_ref, page_rel)
    except (StructureError, fsops.PathGuardError):
        entries = ()
    for entry in entries:
        digest.update(b"\0")
        digest.update(layout.dump_json(entry.to_dict()))
    return f"rev-{digest.hexdigest()[:16]}"


def _space_revision(pages: Sequence[Any], relations: Sequence[Any], aliases: Sequence[Any]) -> str:
    digest = hashlib.sha256()
    for record in sorted(pages, key=lambda item: item.page_id):
        digest.update(record.page_id.encode("utf-8"))
        digest.update(b"\0")
        digest.update(record.revision.encode("utf-8"))
        digest.update(b"\0")
        digest.update(str(record.parent_id).encode("utf-8"))
        digest.update(b"\0")
        digest.update(record.order.encode("utf-8"))
        digest.update(b"\0")
    for relation in relations:
        digest.update(layout.dump_json(relation.to_dict()))
        digest.update(b"\0")
    for alias in aliases:
        digest.update(layout.dump_json(alias.to_dict()))
        digest.update(b"\0")
    return f"rev-{digest.hexdigest()[:16]}"


# ---------------------------------------------------------------------------
# 入向引用（「缺失不传播删除」的证据）
# ---------------------------------------------------------------------------


def inbound_references(model: Any, kind: str, object_id: str) -> tuple[str, ...]:
    """列出指向某对象的引用（关系端点、file_ids、正文块引用、alias）。

    `kind` 用 core 的引用种类（`page` / `file`）。返回的是**位置描述**，不是路径。
    """

    found: list[str] = []
    for relation in model.relations:
        for endpoint in (relation.source, relation.target):
            try:
                ref = parse_reference(endpoint)
            except Exception:
                continue
            if ref.kind == kind and ref.id == object_id:
                found.append(f"relation:{relation.relation_id}")
                break
    for page in model.pages.values():
        if kind == KIND_FILE and object_id in page.file_ids:
            found.append(f"page:{page.page_id}.file_ids")
        if kind == KIND_FILE and isinstance(page.content, ast.Document):
            if object_id in ast.file_ids_in_document(page.content):
                found.append(f"page:{page.page_id}.content")
        if kind == KIND_PAGE and isinstance(page.content, ast.Document):
            for target in ast.link_targets(page.content):
                try:
                    ref = parse_reference(target)
                except Exception:
                    continue
                if ref.kind == KIND_PAGE and ref.id == object_id:
                    found.append(f"page:{page.page_id}.content")
                    break
        if kind == KIND_PAGE and isinstance(page.content, str):
            if f"page:{object_id}" in page.content:
                found.append(f"page:{page.page_id}.content")
    for alias in model.aliases:
        try:
            ref = parse_reference(alias.target)
        except Exception:
            continue
        if ref.kind == kind and ref.id == object_id:
            found.append(f"alias:{alias.scope}:{alias.alias}")
    return tuple(sorted(set(found)))


def _compare_with_baseline(
    baseline: Baseline,
    model: Any,
    page_paths: Mapping[str, str],
    file_paths: Mapping[str, str],
) -> list[Notice]:
    notices: list[Notice] = []
    for page_id, old_rel in sorted(baseline.page_paths.items()):
        if page_id not in model.pages:
            inbound = inbound_references(baseline.model, KIND_PAGE, page_id)
            notices.append(
                notice(
                    "page_missing",
                    f"上一份清单里的 Page 不再出现（不传播删除；入向引用 {list(inbound)} 需人工处置）",
                    page_id,
                )
            )
            continue
        new_rel = page_paths.get(page_id, old_rel)
        if new_rel != old_rel:
            notices.append(
                notice(
                    "page_moved",
                    f"页面目录位置变了但 PageId 未变：{old_rel or '<root>'} → {new_rel or '<root>'}"
                    "（接纳为新位置；旧相对链接若断裂会进 unresolved）",
                    page_id,
                )
            )
    for file_id, old_rel in sorted(baseline.file_paths.items()):
        if file_id not in model.files:
            inbound = inbound_references(baseline.model, KIND_FILE, file_id)
            notices.append(
                notice(
                    "file_missing",
                    f"上一份清单里的 File 不再出现（不传播删除；入向引用 {list(inbound)} 需人工处置）",
                    file_id,
                )
            )
            continue
        if file_paths.get(file_id, old_rel) != old_rel:
            notices.append(
                notice(
                    "file_relocated",
                    f"File 物理位置变了但 FileId 未变：{old_rel} → {file_paths.get(file_id)}",
                    file_id,
                )
            )
    return notices


# ---------------------------------------------------------------------------
# 写入
# ---------------------------------------------------------------------------


def save_space(
    model: Any,
    root: str,
    *,
    page_paths: Mapping[str, str] | None = None,
    blobs: Mapping[str, bytes] | None = None,
    space_meta: layout.SpaceMeta | None = None,
    tracker: consistency.ConsistencyTracker | None = None,
    prune: bool = False,
    expected_revision: str | None = None,
    expected_sha256: Mapping[str, str] | None = None,
    force: bool = False,
    allow_hardlinks: bool | Callable[[str], bool] = False,
) -> SaveResult:
    """把模型物化到目录（§12.2 骨架：独占窗口 → 暂存 → 逐项发布 → 校后像）。

    - `expected_revision` 非空即拒绝：本地开放目录给不出条件写保证（契约 §12.2）。
    - `expected_sha256`：`{空间相对路径: 期望 sha256}`，写入前
     逐个复核**当前**字节；不符（含「要求 absent 却存在」）即 `revision_conflict`，
     一个字节都不发布。这是单写者乐观锁（不是整树 CAS）——`expected_revision` 的
     「无法证明没有外部写者」结论仍然成立。
    - `blobs`：FileId → 字节；缺的从既有物理位置回读，仍缺则拒绝（不写半套）。
    - `prune=False`（默认）：磁盘上多余的受管产物只报告不删除（「扫描不到 ≠ 删除」）。

    ** 增量写**：只暂存/发布/回读的产物 = 字节真的变了的那些。判定顺序是

    1. `.wiki/catalog.json` 的 `stat + sha256` 同时命中 → 跳过（不读字节）；
    2. 否则读盘逐字节比较 → 相同跳过、不同才写；
    3. 磁盘上不存在 → **无条件重写**（缺字节不是「无变化」，自愈语义保留）。

    契约 §12.2「最后校验整组后像」的前提写在这里：**发布过的**路径逐个回读比对；
    **跳过**的路径依赖「本轮 load 已校验 / 目录 stat+sha 命中」这一前提（`file_verify`
    回执如实给出 `mode`、`hits`、`hash_at`）。前提不成立的调用方请传 `force=True`
    强制全量重写（修复/排障逃生门）。

    1.0.1：成功后把当前模型态背书为 `.wiki/page-baseline.json`（`SaveResult.page_verify`）。
    这是页面正文的**期望声明**，与 catalog 的观测缓存不同：手改过的正文在此被显式接受为
    新基线（回执 `drifted_before` 给出吞下的页数），下一次 load 才能检出新的偏离。
    基线写失败不改变本次写入结果（`status=failed`，下一次受管写重试）。
    
  """

    if expected_revision is not None:
        raise AdapterRejected(
            "capability_unsupported",
            "本地目录后端无法证明没有外部写者，不能声明条件写（§12.2：不得用「写前再看一眼」"
            "冒充原子比较并交换）",
            hints=("若要条件写，需要独占窗口保证（卷级快照/事务后端）；本批返回 capability_unsupported",),
        )

    space_ref = fsops.strip_long_prefix(str(root))
    tracker = tracker or consistency.ConsistencyTracker(space_ref)
    notices: list[Notice] = []
    violations: list[Violation] = []

    blocking = [item for item in validate_space(model) if item.severity == "error"]
    if blocking:
        raise AdapterRejected(
            "invalid_tree",
            f"模型有 {len(blocking)} 条结构错误，拒绝落盘："
            + "; ".join(f"{item.code}: {item.message}" for item in blocking[:3]),
            hints=("先用 core 的 apply_command 修正结构，或从物理树重新 load",),
        )

    existing_meta: layout.SpaceMeta | None = None
    try:
        existing_meta = layout.read_space_meta(space_ref)
    except StructureError:
        existing_meta = None
    if existing_meta is not None and existing_meta.space_id != model.space_id:
        raise AdapterRejected(
            "invalid_tree",
            f"目标目录已属于另一个 Space（{existing_meta.space_id}），拒绝覆盖",
            object_id=existing_meta.space_id,
        )
    meta = space_meta or existing_meta or layout.SpaceMeta(model.space_id, model.root_page_id)

    # 目录分配只做一次：save 的归档检测与渲染必须看到同一份绑定
    paths_map = layout.assign_page_paths(model, page_paths)
    dir_cache: dict[str, str] = {}
    catalog = catalog_mod.load_catalog(space_ref)
    # 1.0.1：受管写的「上一次背书」——用于给出本次吞下的正文漂移数，并把未变页面的
    # endorsed_at 沿用到新基线（diff 只反映真实变化）。
    previous_baseline = page_baseline.load_baseline(space_ref)
    counters = {"hits": 0, "hashed": 0}
    touched: set[str] = set()
    pending: dict[str, str] = {}  # 需要重新拿字节的 FileId → 目标相对路径

    def want_payload(file_id: str, target: str) -> bool:
        """第一遍：只问每个 File 的目标落点，并登记「必须写」的那些（不嵌字节）。"""

        if force:
            pending[file_id] = target
            return False
        record = model.files[file_id]
        info = _stat_or_none(space_ref, target, dir_cache)
        if info is not None:
            cached = catalog.lookup(target, info)
            if (
                cached is not None
                and cached == record.sha256
                and int(info.st_size) == record.size
            ):
                counters["hits"] += 1
                touched.add(target)
                return False
        pending[file_id] = target
        return False

    outputs, render_notices = layout.render_space(
        model,
        page_paths=paths_map,
        space_meta=meta,
        file_bytes=None,
        payload_filter=want_payload,
    )
    notices.extend(render_notices)
    # 文件级条件写（R2）：在所有暂存/发布之前复核，不符即一个字节都不写
    if expected_sha256:
        conflicts = _check_expected_sha256(space_ref, expected_sha256)
        if conflicts:
            raise AdapterRejected(
                "revision_conflict",
                f"{len(conflicts)} 个目标的前像 sha256 与期望不符（拒绝写半套）：{conflicts[:3]}",
                hints=("重新 load 取得当前字节摘要后再提交（单写者乐观锁）",),
            )
    # 投影漂移 → 旧人工稿另存（不覆盖、不丢弃），新投影照常写 __index__.md
    outputs.update(_manual_projection_archives(space_ref, model, paths_map, outputs, notices))

    # 只给「需要写」的 File 取字节（其余不读 790MB）：源落点==目标落点即已就位
    resolved, origins = _resolve_blobs(model, space_ref, blobs, only=set(pending))
    for file_id, payload in resolved.items():
        target = pending[file_id]
        if not force and origins.get(file_id, "") == target:
            # 既有物理位置就是目标落点，且字节已按声明校验 → 不重写，只记目录
            info = _stat_or_none(space_ref, target, dir_cache)
            if info is not None:
                catalog.record(target, info, model.files[file_id].sha256)
                touched.add(target)
            continue
        outputs[target] = payload

    # 增量判定：字节相同 → 跳过（不暂存、不发布、不回读）
    selected: dict[str, bytes] = {}
    skipped: list[str] = []
    for relative, expected in outputs.items():
        if not force and _output_matches_disk(space_ref, relative, expected, catalog, dir_cache):
            skipped.append(relative)
            continue
        selected[relative] = expected

    _ensure_root(space_ref)
    layout.ensure_space_gitignore(space_ref)  # 增量合并：受管规则缺则追加（幂等）

    window = tracker.begin_write()
    removed: list[str] = []
    published: list[str] = []
    staged: dict[str, str] = {}
    catalog_write = "skipped"
    object_stats: dict[str, int] = {"files": 0, "written": 0, "present": 0}
    try:
        # --- Page 自持对象双写（version-chain M1-A）----------------------------
        # 顺序：**先落对象字节，再物化 __files__/<path> 并写 manifest**。M1-A 只做写入面，
        # 读路径仍按既有逻辑（M1-B 才按 storage 切换读取来源）。对象是内容寻址的，
        # 中途失败留下的最坏后果是一份「暂时没人引用」的对象（GC 面在 M1-D）。
        object_stats = _write_objects(
            space_ref,
            model,
            paths_map,
            blobs,
            resolved,
            allow_hardlinks=allow_hardlinks,
        )
        staged = _stage_all(space_ref, window.stage_dir, selected)
        published = _publish_all(space_ref, staged, selected)
        failures = _verify_postimages(space_ref, selected)
        if failures:
            raise AdapterRejected(
                "invalid_tree",
                f"后像校验失败（{len(failures)} 项）：{failures[:3]}",
                hints=(
                    "按 §12.2：证据不足时该次操作应冻结为 indeterminate，保留人工修改，不要按日志强制覆盖",
                    "本批没有 operation_id/恢复日志，调用方须重新 load 判定实际状态",
                ),
                status=STATUS_INDETERMINATE,
                published=published,
            )
        if prune:
            removed = _prune(space_ref, outputs, notices)
            removed.extend(_prune_empty_dirs(space_ref, removed, outputs, notices, violations))
        else:
            notices.extend(_stale_notices(space_ref, outputs))
        _clear_publish_breadcrumb(space_ref)
        catalog_write = _refresh_catalog(space_ref, catalog, published, selected, dir_cache)
    except BaseException:
        _cleanup_staged(staged)
        tracker.end_write(window, committed=False)
        raise
    tracker.end_write(window, committed=True)

    # 1.0.1：发布 + 后像校验都通过之后，才把当前模型态背书为页面正文基线。
    # 写失败只影响下一次的检出能力（基线偏旧 = 报 drift），不影响本次写入结果。
    page_verify, page_notices = page_baseline.endorse(
        space_ref, model, paths_map, previous=previous_baseline
    )
    notices.extend(page_notices)

    summary = catalog.summary(
        mode="incremental", hits=counters["hits"], hashed=counters["hashed"], touched=touched
    )
    summary.update(
        {
            "force": force,
            "written": len(published),
            "skipped": len(skipped),
            "catalog_write": catalog_write,
            "objects": object_stats,
        }
    )
    return SaveResult(
        space_ref=space_ref,
        published=tuple(published),
        removed=tuple(removed),
        notices=tuple(notices),
        consistency=consistency.WRITE_PER_FILE_ATOMIC,
        stage_dir=window.stage_dir,
        blob_source=tuple(sorted(resolved)),
        violations=tuple(violations),
        skipped=tuple(skipped),
        file_verify=summary,
        page_verify=page_verify,
    )


def _stat_or_none(
    space_ref: str, relative: str, dir_cache: dict[str, str] | None = None
) -> os.stat_result | None:
    """`stat_guarded` 的「不存在/不可审计都当没有」包装（只用于增量判定）。"""

    try:
        return fsops.stat_guarded(space_ref, relative, dir_cache=dir_cache)
    except fsops.PathGuardError:
        return None


def _output_matches_disk(
    space_ref: str,
    relative: str,
    expected: bytes,
    catalog: catalog_mod.Catalog,
    dir_cache: dict[str, str] | None,
) -> bool:
    """目标磁盘上的字节是否**已经**等于本次要写的字节（复用目录缓存先试 stat）。"""

    info = _stat_or_none(space_ref, relative, dir_cache)
    if info is None:
        return False
    if int(info.st_size) != len(expected):
        return False
    digest = hashlib.sha256(expected).hexdigest()
    cached = catalog.lookup(relative, info)
    if cached is not None:
        return cached == digest
    try:
        current = fsops.read_guarded(space_ref, relative).data
    except fsops.PathGuardError:
        return False
    if current != expected:
        return False
    catalog.record(relative, info, digest)
    return True


def _refresh_catalog(
    space_ref: str,
    catalog: catalog_mod.Catalog,
    published: Sequence[str],
    selected: Mapping[str, bytes],
    dir_cache: dict[str, str] | None,
) -> str:
    """发布后把新字节绑到新 stat 上，再尽力写回目录（失败不影响正确性）。"""

    for relative in published:
        info = _stat_or_none(space_ref, relative, dir_cache)
        if info is None:
            continue
        catalog.record(relative, info, hashlib.sha256(selected[relative]).hexdigest())
    return catalog_mod.write_catalog(space_ref, catalog)


#: 部分发布失败时留下的面包屑（**不是**恢复日志：只记「上次写入没闭合」和已发布前缀）
BREADCRUMB_NAME = ".incomplete-publish.json"
BREADCRUMB_SCHEMA = "wiki-publish-breadcrumb/v1"


def breadcrumb_rel() -> str:
    return f"{layout.SPACE_DIR}/{BREADCRUMB_NAME}"


def _write_publish_breadcrumb(space_ref: str, relative: str, published: Sequence[str]) -> None:
    payload = layout.dump_json(
        {
            "schema": BREADCRUMB_SCHEMA,
            "failed_at": relative,
            "published": list(published),
            "note": "上一次受管写入中途失败：已发布的条目可能已生效，请重新 load 判定实际状态；"
            "本文件不是恢复日志，不提供幂等或回滚保证（operation_id 取代）",
        }
    )
    try:
        fsops.atomic_write(
            os.path.join(space_ref, layout.SPACE_DIR, BREADCRUMB_NAME), payload
        )
    except (fsops.PathGuardError, OSError):
        pass  # 面包屑是尽力而为：写不出来不能掩盖真正的失败原因


def _read_publish_breadcrumb(space_ref: str) -> dict[str, Any] | None:
    relative = breadcrumb_rel()
    try:
        raw = fsops.read_guarded(space_ref, relative).data
    except fsops.PathGuardError:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {"schema": None, "unparsable": True}
    return data if isinstance(data, dict) else {"schema": None, "unparsable": True}


def _breadcrumb_notices(space_ref: str) -> list[Notice]:
    """上一次受管写入没闭合 → 报告混合态（**只报告，不自动修复**）。

        D5：部分发布失败时物理事实就是「混合态」，靠回执信息诚实（indeterminate
        + 已发布前缀清单）+ 这一次 load 的显式报告，而不是假装 rejected 或悄悄重放。
        
    """

    data = _read_publish_breadcrumb(space_ref)
    if data is None:
        return []
    if data.get("unparsable"):
        return [
            notice(
                "post_publish_mixed_state",
                f"{breadcrumb_rel()} 存在但无法解析：上次受管写入可能未闭合，请人工核对后删除该文件",
                "",
            )
        ]
    published = data.get("published") or []
    return [
        notice(
            "post_publish_mixed_state",
            f"上次受管写入在 {data.get('failed_at')!r} 处失败，已发布 {len(published)} 条"
            f"（{list(published)[:3]}…）：磁盘可能是混合态，请核对后再写入；"
            f"确认后删除 {breadcrumb_rel()}",
            str(data.get("failed_at") or ""),
        )
    ]


def _clear_publish_breadcrumb(space_ref: str) -> None:
    relative = breadcrumb_rel()
    try:
        fsops.resolve_inside(space_ref, relative, writing=True)
    except fsops.PathGuardError:
        return
    try:
        os.unlink(fsops.to_api_path(os.path.join(space_ref, layout.SPACE_DIR, BREADCRUMB_NAME)))
    except OSError:  # pragma: no cover - 清不掉不影响正确性
        pass


def _manual_projection_archives(
    space_ref: str,
    model: Any,
    paths_map: Mapping[str, str],
    outputs: Mapping[str, bytes],
    notices: list[Notice],
) -> dict[str, bytes]:
    """Rich 页的 `__index__.md` 若与**将要写入**的投影不一致，把旧稿另存为 `__index__.manual.md`。

    契约 §12.1 第 4 行：「Rich 页仅改 __index__.md 是投影偏离，原 AST 不变；报告并允许另存差异，
    不自动覆盖人工稿」。load 已经只报告不动字节；save 是显式写入动作，所以在这里
    既写新投影、也**保留**人工稿（原字节照存，不重新编码）。
    """

    archives: dict[str, bytes] = {}
    for page_id, record in model.pages.items():
        if record.content_profile != PROFILE_RICH or not isinstance(record.content, ast.Document):
            continue
        relative = paths_map.get(page_id, "")
        body_rel = layout.plain_body_rel(relative)
        if body_rel not in outputs:
            continue  # 本次不写该页投影（理论上不会发生，防御用）
        try:
            existing = fsops.read_guarded(space_ref, body_rel).data
        except fsops.PathGuardError:
            continue  # 没有投影文件（可选）或读不到 → 无可归档
        # 与 load 侧**同一份**判定：decode_text（LF 归一）+ layout.projection_matches（strip）
        try:
            stored, _ = layout.decode_text(existing, subject=body_rel)
        except StructureError:
            stored = None  # 人工稿不是合法 UTF-8：无法比较 → 按漂移处理（原字节照样归档）
        if stored is not None and layout.projection_matches(stored, record.content):
            continue
        if stored is not None and not stored.strip():
            continue  # 空投影没有任何人工内容可保存，直接按投影覆盖
        archive_rel = layout.manual_archive_rel(relative)
        try:
            previous = fsops.read_guarded(space_ref, archive_rel).data
        except fsops.PathGuardError:
            previous = None
        if previous is not None and previous != existing:
            notices.append(
                notice(
                    "manual_archive_replaced",
                    f"{archive_rel} 已存在且内容不同：本次把当前人工稿写入该存档（旧存档被替换）",
                    page_id,
                )
            )
        notices.append(
            notice(
                "projection_drift",
                f"Rich 页 {page_id} 的 {layout.PLAIN_BODY_NAME} 与将写投影不一致："
                f"人工稿已另存 {archive_rel}（不覆盖、不丢弃），__index__.md 按 AST 重新投影",
                page_id,
            )
        )
        archives[archive_rel] = existing
    return archives


def _resolve_blobs(
    model: Any,
    space_ref: str,
    blobs: Mapping[str, bytes] | None,
    *,
    only: set[str] | None = None,
) -> tuple[dict[str, bytes], dict[str, str]]:
    """补齐 File 字节并**按声明校验**：显式给 > 既有物理位置回读 > 拒绝（不留半套）。

        D3：`blobs` 是调用方给的字节，必须与 `FileRecord.sha256`/`size` 一致——
        否则「写进去的字节」与「清单声明的身份」对不上，下一次 load 立刻 `file_hash_mismatch`，
        等于受管写入自己制造损坏。校验发生在**任何写入之前**。：`only` 非空时只解析这些 FileId（增量写只给「需要写」的取字节；其余不读）。
        返回值第二项 `origins`：`file_id → 读到的既有相对路径`（来自 `blobs` 的记空串）。

        `blob-transport B1`：既有位置内容若是 **LFS 指针**，不当作可用字节（继续看下一个
        位置）；最终仍拿不到真实字节就 fail-closed 拒绝，提示 `git lfs pull`。
        
    """

    provided = dict(blobs or {})
    unknown = sorted(set(provided) - set(model.files))
    if unknown:
        raise AdapterRejected(
            "invalid_tree",
            f"blobs 里的 FileId 不在模型中：{unknown[:5]}（不写无主字节）",
            object_id=unknown[0],
        )
    resolved: dict[str, bytes] = {}
    origins: dict[str, str] = {}
    missing: list[str] = []
    mismatched: list[str] = []
    not_fetched: list[str] = []
    for file_id, record in model.files.items():
        if only is not None and file_id not in only:
            continue
        if getattr(record, "ref", None) is not None:
            # 上游引用：字节不属于本 Page，回存不需要也不接受本地字节
            continue
        if file_id in provided:
            payload = provided[file_id]
            actual_sha = hashlib.sha256(payload).hexdigest()
            if actual_sha != record.sha256 or len(payload) != record.size:
                mismatched.append(
                    f"{file_id}: 声明 {record.sha256[:12]}/{record.size}B，"
                    f"实测 {actual_sha[:12]}/{len(payload)}B"
                )
                continue
            resolved[file_id] = payload
            origins[file_id] = ""
            continue
        found = None
        found_sha = ""
        found_at = ""
        pointer_at = ""
        for location in record.locations:
            raw = str(location.get("path") or "")
            if not raw:
                continue
            try:
                data = fsops.read_guarded(space_ref, raw).data
            except fsops.PathGuardError:
                continue
            if objects_mod.is_lfs_pointer(data):
                # 未拉取的 LFS 指针不是可用字节；继续看下一个位置（如 legacy 物化视图）
                pointer_at = raw
                continue
            found = data
            found_sha = hashlib.sha256(found).hexdigest()
            found_at = raw
            break
        if found is None:
            if pointer_at:
                not_fetched.append(f"{file_id}: {pointer_at}")
            else:
                missing.append(file_id)
            continue
        if found_sha != record.sha256 or len(found) != record.size:
            mismatched.append(
                f"{file_id}: 声明 {record.sha256[:12]}/{record.size}B，"
                f"既有字节 {found_sha[:12]}/{len(found)}B"
            )
            continue
        resolved[file_id] = found
        origins[file_id] = found_at
    if mismatched:
        raise AdapterRejected(
            "invalid_tree",
            f"{len(mismatched)} 个 File 的字节与声明不符（sha256/size 不一致，拒绝写半套）：{mismatched[:3]}",
            hints=("先修正 FileRecord 的 sha256/size，或显式接纳新字节（契约 §12.1 第 4 行）",),
        )
    if not_fetched:
        raise AdapterRejected(
            "invalid_tree",
            f"{len(not_fetched)} 个 File 的字节是未拉取的 LFS 指针（本地拿不到真实字节，"
            f"拒绝写半套）：{not_fetched[:3]}",
            hints=(
                "在工作区执行 `git lfs pull` 拉取真实字节后重试",
                "或把这些 FileId 的真实字节放进 blobs（save 不会把指针当对象写回）",
            ),
        )
    if missing:
        raise AdapterRejected(
            "invalid_tree",
            f"{len(missing)} 个 File 没有可用字节（save 不做全量物化时不得留半套）：{sorted(missing)[:5]}",
            hints=(
                "把这些 FileId 的字节放进 blobs，或先把既有物理文件放回原位置",
                "若对象是未拉取的 LFS 指针，请先执行 `git lfs pull`",
            ),
        )
    return resolved, origins


def _write_objects(
    space_ref: str,
    model: Any,
    paths_map: Mapping[str, str],
    blobs: Mapping[str, bytes] | None,
    resolved: Mapping[str, bytes],
    *,
    allow_hardlinks: bool | Callable[[str], bool] = False,
) -> dict[str, int]:
    """把 `storage=objects` 的 File 先写进各自 Page 的对象区（双写第一步）。

    判定口径（与 `objects.probe` 同源，M1-A 返修 P2-1）：

    - `probe` 说「在位且内容 sha 对得上」→ 幂等 no-op（计入 `present`）；
    - 不在位 → 写；**在位但内容不符** → `overwrite=True` 用本次 save 的字节重写（自愈）；
    - 探测/写入抛 `PathGuardError`（硬链接、重解析点、目录占位、逃逸…）→ 包装成
      `invalid_tree` 的 `AdapterRejected`，不裸逸出 `save_space`；
    - `allow_hardlinks=True`（`lfs-dedup`）：既有的硬链接对象不再视为违约——探测按
      sha 判在位，需要重写时 `put(overwrite=True)` 用暂存 + `os.replace` 断开链接；
    - 缺字节时按既有优先级补齐：显式 `blobs` > 既有物理位置回读 > 拒绝（不留半套）；
    - 写对象发生在**任何文本产物发布之前**：对象写入失败时，磁盘上不会出现
      「manifest 说 objects、对象区却没有」的半套状态。

    `written` 含「新写」与「自愈重写」两类（都是本轮真的落了字节的对象数）。
    """

    targets: dict[str, str] = {}
    for file_id, record in model.files.items():
        if getattr(record, "storage", "") != STORAGE_OBJECTS:
            continue
        if getattr(record, "ref", None) is not None:
            # 上游引用：本 Page 不拥有字节，绝不写对象区
            continue
        if record.owner_page_id not in paths_map:
            raise AdapterRejected(
                "invalid_tree",
                f"File {file_id} 的 owner_page_id 不在模型中：{record.owner_page_id}",
                object_id=file_id,
            )
        targets[file_id] = paths_map[record.owner_page_id]
    if not targets:
        return {"files": 0, "written": 0, "present": 0}

    present = 0
    missing: list[str] = []
    healed: list[str] = []
    for file_id, page_rel in sorted(targets.items()):
        record = model.files[file_id]
        page_allows = _allows_hardlinks(allow_hardlinks, page_rel)
        try:
            state = objects_mod.probe(
                space_ref, page_rel, record.sha256, allow_hardlinks=page_allows
            )
        except fsops.PathGuardError as exc:
            raise AdapterRejected(
                "invalid_tree",
                f"Page 对象探测失败（{exc.code}）：{exc.message}",
                object_id=file_id,
                hints=("对象落点必须是本 Page 对象区里的普通文件（非重解析点、非硬链接）",),
            ) from exc
        if state.present and state.ok:
            present += 1
            continue
        missing.append(file_id)
        if state.present or state.reason == objects_mod.REASON_NOT_FETCHED:
            # 在位但坏了 → 自愈重写；未拉取的 LFS 指针 → 用本次 save 的真实字节覆盖
            # （lfs-swap 工作树本来就该是真实字节；lfs-dedup 之后可重新 dedup）
            healed.append(file_id)

    if missing:
        supplied: dict[str, bytes] = {
            file_id: resolved[file_id] for file_id in missing if file_id in resolved
        }
        need = [file_id for file_id in missing if file_id not in supplied]
        if need:
            extra, _origins = _resolve_blobs(model, space_ref, blobs, only=set(need))
            supplied.update(extra)
        for file_id in missing:
            record = model.files[file_id]
            try:
                objects_mod.put(
                    space_ref,
                    targets[file_id],
                    supplied[file_id],
                    sha256=record.sha256,
                    overwrite=file_id in healed,
                    allow_hardlinks=_allows_hardlinks(
                        allow_hardlinks, targets[file_id]
                    ),
                )
            except fsops.PathGuardError as exc:
                raise AdapterRejected(
                    "invalid_tree",
                    f"Page 对象写入失败（{exc.code}）：{exc.message}",
                    object_id=file_id,
                    hints=("对象区必须与 Space 同卷，且不得是重解析点/硬链接",),
                ) from exc
    return {"files": len(targets), "written": len(missing), "present": present}


def _ensure_root(space_ref: str) -> None:
    try:
        os.makedirs(fsops.to_api_path(space_ref), exist_ok=True)
    except OSError as exc:
        raise AdapterRejected("invalid_tree", f"Space 根目录不可建：{space_ref}（{exc}）") from exc


def _safe_parts(relative: str) -> tuple[str, ...]:
    """产物相对路径 → 分段（**任何**可疑形态直接拒：`..`/绝对/盘符/保留名）。

        D1：暂存与发布都必须用这份分段拼物理路径，绝不能直接
        `os.path.join(dir, relative)`——`relative` 里带 `..` 时会写到目录之外。
        
    """

    try:
        return fsops.logical_parts(relative)
    except fsops.PathGuardError as exc:
        raise AdapterRejected(
            "invalid_tree",
            f"产物路径非法（{exc.code}）：{relative!r}（不得含 '..' 或逃逸 Space）",
            object_id=relative,
        ) from exc


def _stage_all(space_ref: str, stage_dir: str, outputs: Mapping[str, bytes]) -> dict[str, str]:
    """把每个产物的字节写进暂存区（同卷）；返回 相对路径 → 暂存文件路径。

    先过**写路径防护**（目标侧：重解析点/硬链接/越界），再落暂存字节；
    暂存路径由 `_safe_parts` 逐段拼出来，物理上不可能跑出 `stage_dir`。
    """

    staged: dict[str, str] = {}
    for relative in sorted(outputs, key=_publish_key):
        parts = _safe_parts(relative)
        try:
            fsops.resolve_inside(
                space_ref, relative, writing=True, expect="any", may_be_missing=True
            )
        except fsops.PathGuardError as exc:
            raise AdapterRejected(
                "invalid_tree",
                f"写入路径被防护拒绝（{exc.code}）：{relative}",
                object_id=relative,
            ) from exc
        target = os.path.join(stage_dir, *parts)
        staged[relative] = fsops.stage_bytes(target, outputs[relative])
    return staged


def _cleanup_staged(staged: Mapping[str, str]) -> None:
    """失败清理：把还没发布出去的暂存文件删掉（发布的已由 `os.replace` 消费）。"""

    for path in staged.values():
        try:
            os.unlink(fsops.to_api_path(path))
        except OSError:
            continue


def _publish_key(relative: str) -> tuple[int, str]:
    name = relative.rsplit("/", 1)[-1]
    priority = _PUBLISH_ORDER.get(name, 1)
    return priority, relative


def _verify_postimages(space_ref: str, outputs: Mapping[str, bytes]) -> list[str]:
    """发布后回读校验整组后像（契约 §12.2「最后校验整组后像」）。

    返回不符项（空 = 全部一致）。**只回读自己刚写的那些路径**，不做全量重扫——
    全量一致性要靠 `load_space` + 一致性等级，不是这里的事。
    """

    failures: list[str] = []
    for relative, expected in sorted(outputs.items(), key=lambda item: _publish_key(item[0])):
        try:
            actual = fsops.read_guarded(space_ref, relative).data
        except fsops.PathGuardError as exc:
            failures.append(f"{relative}: {exc.code}")
            continue
        if actual != expected:
            failures.append(f"{relative}: 字节不符（应为 {len(expected)}B，实际 {len(actual)}B）")
    return failures


def _publish_all(space_ref: str, staged: Mapping[str, str], outputs: Mapping[str, bytes]) -> list[str]:
    """逐项发布：**先审计**（写路径防护）→ 再建父目录 → 最后同卷 `os.replace`。

    审计必须在 `os.makedirs` 之前（D1）：否则越界路径连目录都先被创建出来了。
    发布中途失败按 §12.2 的 `indeterminate` 语义回报（D5）：附「已发布前缀清单」，
    并在 `.wiki/.incomplete-publish.json` 留面包屑，下次 load 报 `post_publish_mixed_state`。
    """

    published: list[str] = []
    for relative in sorted(outputs, key=_publish_key):
        parts = _safe_parts(relative)
        try:
            fsops.resolve_inside(
                space_ref, relative, writing=True, expect="any", may_be_missing=True
            )
        except fsops.PathGuardError as exc:
            raise AdapterRejected(
                "invalid_tree",
                f"写入路径被防护拒绝（{exc.code}）：{relative}",
                object_id=relative,
                hints=(f"此前已发布的条目：{published}" if published else "尚无条目发布",),
                status=STATUS_INDETERMINATE if published else "rejected",
                published=published,
            ) from exc
        target = os.path.join(space_ref, *parts)
        parent = os.path.dirname(target)
        try:
            os.makedirs(fsops.to_api_path(parent), exist_ok=True)
        except OSError as exc:
            raise AdapterRejected(
                "invalid_tree", f"页面目录不可建：{parent}（{exc}）"
            ) from exc
        try:
            fsops.publish_staged(staged[relative], target)
        except fsops.PathGuardError as exc:
            _write_publish_breadcrumb(space_ref, relative, published)
            raise AdapterRejected(
                WRITE_INDETERMINATE,
                f"发布中途失败（{exc.code}）：{relative}",
                object_id=relative,
                hints=(
                    f"状态 = indeterminate（不是 rejected）：此前已发布的 {len(published)} 条可能已生效",
                    "请重新 load 判定实际状态（不得按号重试，也不得假设已回滚）",
                ),
                status=STATUS_INDETERMINATE,
                published=published,
            ) from exc
        published.append(relative)
    return published


def _managed_existing(space_ref: str, outputs: Mapping[str, bytes]) -> list[str]:
    """磁盘上存在但不该再存在的受管产物（只列，不删）。"""

    stale: list[str] = []
    known = set(outputs)
    scan = layout.scan_page_dirs(space_ref)
    for page_dir in scan.page_dirs:
        relative = page_dir.relative
        for name in (layout.PAGE_META_NAME, layout.PLAIN_BODY_NAME, layout.RICH_BODY_NAME):
            candidate = fsops.join_relative(relative, name)
            if candidate in known:
                continue
            if _file_exists(space_ref, candidate):
                stale.append(candidate)
        manifest = layout.manifest_rel(relative)
        if manifest not in known and _file_exists(space_ref, manifest):
            stale.append(manifest)
    for name in (layout.SPACE_META_NAME, layout.RELATIONS_NAME, layout.ALIASES_NAME):
        candidate = f"{layout.SPACE_DIR}/{name}"
        if candidate in known:
            continue
        if _file_exists(space_ref, candidate):
            stale.append(candidate)
    return sorted(set(stale))


def _stale_notices(space_ref: str, outputs: Mapping[str, bytes]) -> list[Notice]:
    return [
        notice(
            "stale_managed_artifact",
            f"磁盘上有模型之外的受管产物（未删除；显式 prune 才会清理）：{item}",
            item,
        )
        for item in _managed_existing(space_ref, outputs)
    ]


def _prune(space_ref: str, outputs: Mapping[str, bytes], notices: list[Notice]) -> list[str]:
    """显式清理受管产物（只删固定布局里的文件名，不动用户自己的文件、不删非空目录）。"""

    removed: list[str] = []
    for relative in _managed_existing(space_ref, outputs):
        try:
            fsops.resolve_inside(space_ref, relative, writing=True)
        except fsops.PathGuardError as exc:
            notices.append(
                notice("prune_skipped", f"清理被防护拒绝（{exc.code}）：{relative}", relative)
            )
            continue
        try:
            os.unlink(fsops.to_api_path(os.path.join(space_ref, relative.replace("/", os.sep))))
            removed.append(relative)
        except OSError as exc:
            notices.append(notice("prune_failed", f"清理失败（{exc}）：{relative}", relative))
    return removed


def _prune_empty_dirs(
    space_ref: str,
    removed_files: Sequence[str],
    outputs: Mapping[str, bytes],
    notices: list[Notice],
    violations: list[Violation],
) -> list[str]:
    """把本次 prune **自己删空**的页面目录逐级 `rmdir`。

        为什么必须做：`scan_page_dirs` 把每个子目录都当页面目录看，一个空的 `alpha/beta/`
        会让下一次 load 报 `missing_page_meta` → 整棵树不可用。`MovePage + save(prune=True)`
        于是产出**不可用树**，而目录搬迁本来就是 `save_space` 的自然义务。

        范围刻意收窄（不替用户做决定）：

        - 候选 = 「本次删掉过受管文件的目录」及其祖先，且**模型不再占用**该目录；
        - 领域外的空目录（用户自己的空 `drafts/` 之类）根本不在候选里，永不被删；
        - 非空（还有非受管条目）→ **保留**（用户文件优先）并报 `prune_dir_kept`。-N4 裁定：`prune_dir_kept` 从 notice 升级为 **error 级诊断**——保留后的目录会被
        下一次 load 当页面目录而报 `missing_page_meta`（树不可用），这是必须被处理的事实，
        不是观察。
        
    """

    keep = {
        fsops.join_relative(*relative.split("/")[: -1]) for relative in outputs if "/" in relative
    }
    candidates: list[str] = []
    for relative in removed_files:
        parts = relative.split("/")[:-1]
        for depth in range(len(parts), 0, -1):
            candidate = "/".join(parts[:depth])
            if candidate not in keep and candidate not in candidates:
                candidates.append(candidate)
    removed: list[str] = []
    for relative in sorted(candidates, key=lambda item: (-item.count("/"), item)):
        if relative in keep:
            continue
        try:
            fsops.resolve_inside(space_ref, relative, writing=True, expect="dir")
        except fsops.PathGuardError as exc:
            notices.append(
                notice("prune_skipped", f"目录清理被防护拒绝（{exc.code}）：{relative}", relative)
            )
            continue
        directory = fsops.to_api_path(os.path.join(space_ref, *relative.split("/")))
        try:
            entries = os.listdir(directory)
        except OSError as exc:
            notices.append(notice("prune_failed", f"目录不可读（{exc}）：{relative}", relative))
            continue
        if entries:
            violations.append(
                violation(
                    "prune_dir_kept",
                    f"已删除页面的目录里还有非受管条目，目录已保留：{relative}"
                    f"（{sorted(entries)[:3]}…）。保留的目录会被扫描当作页面目录 → 下次 load 报 "
                    "missing_page_meta 而整棵树不可用；若这些条目确认是垃圾，请手工删除该目录后重试",
                    relative,
                )
            )
            continue
        try:
            os.rmdir(directory)
            removed.append(relative)
        except OSError as exc:
            notices.append(notice("prune_failed", f"目录删除失败（{exc}）：{relative}", relative))
    return removed


def _file_exists(space_ref: str, relative: str) -> bool:
    try:
        fsops.resolve_inside(space_ref, relative)
    except fsops.PathGuardError:
        return False
    return True


# ---------------------------------------------------------------------------
# 便捷入口
# ---------------------------------------------------------------------------


def space_meta_of(root: str) -> layout.SpaceMeta:
    return layout.read_space_meta(fsops.strip_long_prefix(str(root)))


def init_conflicts(root: str) -> tuple[str, ...]:
    """`init_space` 默认拒绝的既有条目（**隐藏条目不算**：`.gitignore`/`.wiki` 等）。

    只扫顶层：`init_space` 只写根级必需文件，深层内容由调用方自行判断。
    """

    space_ref = fsops.strip_long_prefix(str(root))
    if not os.path.isdir(fsops.to_api_path(space_ref)):
        return ()
    conflicts = [
        entry.name for entry in fsops.iter_children(space_ref) if not entry.name.startswith(".")
    ]
    return tuple(sorted(conflicts))


def init_space(
    root: str,
    *,
    space_id: str,
    root_page_id: str,
    force: bool = False,
    gitignore_report: dict[str, Any] | None = None,
) -> layout.SpaceMeta:
    """初始化一个空 Space（只写 `.wiki/space.json` 与根 `__page__.json`/空 `__index__.md`）。

        契约 §2：空正文也要有权威表示（空 `__index__.md`），根目录同时是挂载点与根 Page。

        **不改既有内容**：

        - 默认：目标目录含任何非隐藏既有条目 → 拒绝 `target_not_empty`（消息列出冲突项），
          一个字节都不写；
        - `force=True`：显式承担「把该目录当 Space 根」的风险。此时**只写 Space 必需文件**
          （`.wiki/space.json`、根 `__page__.json`、根 `__index__.md`、`.gitignore`），
          其它非 Space 文件/目录一律不动；已存在 Space 的 `space_id` **不允许被改写**。

        `.gitignore` 走**增量合并**（缺的受管规则追加、用户行保留）；`gitignore_report`
        非空时回填本次三态结果（`created/updated/kept` + `added`）。
        
    """

    space_ref = fsops.strip_long_prefix(str(root))
    if not force:
        conflicts = init_conflicts(space_ref)
        if conflicts:
            preview = ", ".join(conflicts[:5]) + ("…" if len(conflicts) > 5 else "")
            raise AdapterRejected(
                "target_not_empty",
                f"目标目录已有 {len(conflicts)} 个既有条目（{preview}），拒绝把已有内容当空 Space 初始化",
                hints=(
                    "确认该目录就是 Space 根目录请显式 --force：只写 Space 必需文件，不动你的其它文件",
                ),
            )
    existing: layout.SpaceMeta | None = None
    try:
        existing = layout.read_space_meta(space_ref)
    except StructureError:
        existing = None
    if existing is not None and existing.space_id != space_id:
        raise AdapterRejected(
            "target_not_empty",
            f"目标已是 Space（{existing.space_id}），拒绝改写其身份为 {space_id}（--force 不改写身份）",
            object_id=existing.space_id,
        )
    _ensure_root(space_ref)
    report = layout.ensure_space_gitignore(space_ref)  # 增量合并：缺的受管规则追加，用户行保留
    if gitignore_report is not None:
        gitignore_report.update(report.to_dict())
    meta = layout.SpaceMeta(space_id=space_id, root_page_id=root_page_id)
    payloads = {
        layout.space_meta_rel(): layout.dump_json(meta.to_dict()),
        layout.page_meta_rel(""): layout.dump_json(
            layout.PageMeta(page_id=root_page_id).to_dict()
        ),
        layout.plain_body_rel(""): b"",
    }
    for relative, data in payloads.items():
        fsops.write_guarded(space_ref, relative, data)
    # 1.0.1：空 Space 的根页正文也进基线——否则新建的 Space 第一次 check 会报
    # 「基线未建立」；init_space 是受管写，它刚写下的空正文就是被背书的内容。
    page_baseline.write_entries(
        space_ref,
        space_id=space_id,
        entries=(
            page_baseline.BaselineEntry(
                page_id=root_page_id,
                path="",
                body_sha256=page_baseline.body_digest(""),
            ),
        ),
    )
    return meta


def requirements_met(capability: AdapterCapability, *, need_atomic: bool = False, need_conditional: bool = False) -> bool:
    """调用方在动手前自检：声明的能力是否覆盖它想要的东西（不满足就自己拒绝）。"""

    if need_atomic and not capability.supports_atomic():
        return False
    if need_conditional and capability.conditional_write != "supported":
        return False
    return capability.usable


__all__ = [
    "ADAPTER_KIND",
    "AdapterCapability",
    "Baseline",
    "LOGICAL_WRITE_OPS",
    "MANAGED_ENTRIES",
    "READABLE_OPS",
    "inbound_references",
    "init_conflicts",
    "init_space",
    "inspect",
    "load_space",
    "load_space_model",
    "requirements_met",
    "save_space",
    "space_meta_of",
]
