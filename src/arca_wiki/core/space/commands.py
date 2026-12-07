"""写入命令对象 + `apply_command` 纯函数（契约 Adapter §2 的操作面，core 实现）。

契约 §2（Adapter 写入命令）在 core 层的纯语义落点：

- 每条命令引用**类型化 ID**；移页验证父链；重排传完整同级集合；移交同时维护新旧
  owner 的排列；正文命令明确 Profile 和唯一权威载荷；改文件字节不改 FileId。
- **基线不含隐式递归删除**（本层 `RemovePage` 只在无子页/无附属文件/无入边引用时允许）。
- 空间修订（`revision`）是条件令牌：`WriteContent(expected_revision=...)` 不匹配即
  `revision_conflict`。

命令对象是**纯数据**，不执行任何副作用；`apply_command(model, command)` 返回
`(新模型, 回执摘要)`，绝不原地改入参模型（不可变更新）。

回执 `code` 直接沿用 forge 错误码词表（`arca_forge.protocol.ErrorCode` 的字符串值）：
`revision_conflict` / `invalid_tree` / `alias_conflict` / `order_exhausted` /
`duplicate_id` / `page_not_found` / `file_not_found` / `capability_unsupported`；
命令参数本身非法用 `usage_error`（词表无 invalid_argument，见偏离记录 D8）。

`revisions`/`id_source` 是纯 core 必需的**确定性注入点**：真实修订与 ULID 由 Backend
提供，测试需要可复现取值（偏离记录 D7）。

"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from ..content import ast
from ..content.alias import AliasRecord, validate_alias
from ..content.file import (
    DEFAULT_MEDIA_TYPE,
    STORAGE_KINDS,
    STORAGE_TEXT,
    FileRecord,
    validate_file,
)
from ..content.page import CONTENT_PROFILES, PROFILE_PLAIN, PageRecord, validate_page
from ..content.relation import KIND_FILE, KIND_PAGE, RelationRecord, parse_reference, validate_relation
from ..errors import CommandRejected, InvalidOrder, InvalidReference, OrderExhausted, Violation, errors
from ..identity import ids as ids_module
from ..identity.ids import validate_id
from ..identity.order import between_order, equidistant_orders, validate_order
from . import model as space_model
from .invariants import alias_claims
from .model import SpaceModel, children, replace_space

# ---------------------------------------------------------------------------
# 命令对象（纯数据）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CreatePage:
    """新增 Page。`order=None` 表示追加到同级末尾。"""

    parent_id: str
    title: str = ""
    page_id: str | None = None
    order: str | None = None
    content_profile: str = PROFILE_PLAIN
    content: str | ast.Document = ""
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True)
class MovePage:
    """移动 Page（改归属）。父链校验在 `apply_command` 里做。"""

    page_id: str
    new_parent_id: str
    order: str | None = None


@dataclass(frozen=True)
class ReorderPages:
    """重排同级：必须传**完整**同级集合。

    `parent_id` 是被排序子页的父页；排根页的子页时传 root_page_id。
    """

    parent_id: str
    ordered_page_ids: tuple[str, ...]


@dataclass(frozen=True)
class RenamePage:
    """改元信息（标题）。标题不是 ID，改名不改变 PageId/正文/引用。"""

    page_id: str
    title: str


@dataclass(frozen=True)
class WriteContent:
    """改正文。必须同时给出 Profile 与唯一权威载荷。"""

    page_id: str
    content_profile: str
    content: str | ast.Document
    expected_revision: str | None = None


@dataclass(frozen=True)
class PutFile:
    """存入/更新文件。`file_id=None` 表示新分配；更新时位置不变。"""

    owner_page_id: str
    filename: str
    media_type: str
    size: int
    sha256: str
    file_id: str | None = None
    locations: tuple[Mapping[str, Any], ...] = ()
    locations_note: str | None = None
    position: int | None = None
    #: 存放域（`text` / `objects`）。None = 沿用既有记录的 storage（新记录为 `text`）。
    #: M2 的附件闸门据此把 blob 直接落到 Page 自持对象区。
    storage: str | None = None
    #: 上游引用坐标（version-chain M1-D/M3-B）：非 None 表示条目字节不属于本 Page，
    #: 只登记 `{project,page,sha256,commit}`；None = 沿用既有记录的 ref（新记录无 ref）。
    ref: Mapping[str, str] | None = None
    #: 显式清空既有 ref（与 `ref=None` 区分：后者是「沿用」）。M3-B 的 `--deepcopy`
    #: 把上游 ref 升级为自有副本时必须置 True，否则记录仍带 ref、字节不会被写入。
    clear_ref: bool = False


@dataclass(frozen=True)
class TransferFile:
    """移交文件归属：同时维护新旧 owner 的 file_ids 排列（契约 §4）。"""

    file_id: str
    new_owner_page_id: str
    position: int | None = None


@dataclass(frozen=True)
class ReorderFileIds:
    """重排某页附属文件：必须传完整集合（成员由 owner 派生，只改排列）。"""

    page_id: str
    file_ids: tuple[str, ...]


@dataclass(frozen=True)
class RemoveFileFromPage:
    """删除一个附属文件：从 owner 的 `file_ids` 移除成员，**并删除 FileRecord**。

        为什么必须同时删记录：契约 §4 规定 `file_ids` 是「成员由 owner 派生」的有序视图，
        只把成员摘掉而留 FileRecord 会让 `file_ownership_mismatch` /
        `file_not_listed_by_owner` 两条不变量立刻变红。「让文件变成无主悬挂」不是本框架的
        合法状态，所以本命令的语义就是「删除文件」，由前置条件保证安全。

        前置（与 `RemovePage` 的引用保护对称）：

        - File 存在，且确实列在 owner 的 `file_ids` 里；
        - **无入边引用**：没有 Relation 端点指向它、没有其他页把它列进 `file_ids`、
          没有正文 AST 块引用它（owner 自己正文里的图片/附件引用也算）；
        - 任一引用存在即拒绝，且不产生任何副作用。

        契约 §6 的「移除原 File」路径走本命令语义：`PromoteFile(keep_file=False)` 内部会先
        做同样的删除，再建 Page。
        
    """

    file_id: str


@dataclass(frozen=True)
class PromoteFile:
    """File → Page（契约 §6 promote_file）：新 PageId，原 File 默认保留。"""

    file_id: str
    title: str
    parent_id: str
    page_id: str | None = None
    order: str | None = None
    content: str = ""
    content_profile: str = PROFILE_PLAIN
    keep_file: bool = True


@dataclass(frozen=True)
class ProjectPage:
    """Page → File 投影（契约 §6 project_page）：新 FileId，原 Page 不变。"""

    page_id: str
    format: str = "markdown"
    file_id: str | None = None
    filename: str | None = None
    position: int | None = None


@dataclass(frozen=True)
class AddRelation:
    """新增独立关系（含 `navigation_entry`）。不按端点去重。"""

    source: str
    target: str
    type: str
    relation_id: str | None = None
    anchor: str | None = None


@dataclass(frozen=True)
class RemoveRelation:
    """删除一条关系：只移除该 relation_id，不删除目标对象，也不删端点相同的关系。"""

    relation_id: str


@dataclass(frozen=True)
class AddAlias:
    scope: str
    alias: str
    target: str


@dataclass(frozen=True)
class RemoveAlias:
    scope: str
    alias: str


@dataclass(frozen=True)
class RemovePage:
    """显式删除叶子页（基线不含隐式递归删除）。"""

    page_id: str


Command = (
    CreatePage
    | MovePage
    | ReorderPages
    | RenamePage
    | WriteContent
    | PutFile
    | TransferFile
    | ReorderFileIds
    | RemoveFileFromPage
    | PromoteFile
    | ProjectPage
    | AddRelation
    | RemoveRelation
    | AddAlias
    | RemoveAlias
    | RemovePage
)


# ---------------------------------------------------------------------------
# 确定性注入点
# ---------------------------------------------------------------------------


class RevisionSequence:
    """确定性 revision 源：`rev-1`, `rev-2`, …（Backend 可换成内容哈希/时钟）。"""

    def __init__(self, prefix: str = "rev", start: int = 0) -> None:
        self.prefix = prefix
        self._counter = start

    def next(self) -> str:
        self._counter += 1
        return f"{self.prefix}-{self._counter}"


class IdSource:
    """ID 源接口。"""

    def new_id(self, namespace: str) -> str:  # pragma: no cover - 接口
        raise NotImplementedError


class UlidIdSource(IdSource):
    """默认 ID 源：时间有序 ULID 风格（`ids.mint_id`）。"""

    def new_id(self, namespace: str) -> str:
        return ids_module.mint_id(namespace)


class SequenceIdSource(IdSource):
    """确定性 ID 源（测试用）：`page_0001`, `page_0002`, …"""

    def __init__(self, start: int = 1) -> None:
        self._counters: dict[str, int] = {}
        self._start = start

    def new_id(self, namespace: str) -> str:
        value = self._counters.get(namespace, self._start)
        self._counters[namespace] = value + 1
        prefix = ids_module.NAMESPACE_PREFIX[namespace]
        return f"{prefix}{value:04d}"


def revision_sequence_for(model: SpaceModel) -> RevisionSequence:
    """从模型现有 revision 续号（`rev-3` → 下一次 `rev-4`）。"""

    revision = model.revision or ""
    if revision.startswith("rev-"):
        tail = revision[4:]
        if tail.isdigit():
            return RevisionSequence(start=int(tail))
    return RevisionSequence()


# ---------------------------------------------------------------------------
# 回执
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CommandReceipt:
    """一次 apply 的结果摘要（Adapter §2 回执的 core 子集）。"""

    command: str
    status: str = "committed"
    affected: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    notes: tuple[str, ...] = ()
    model_revision: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "command": self.command,
            "status": self.status,
            "affected": {key: list(value) for key, value in self.affected.items()},
            "notes": list(self.notes),
            "model_revision": self.model_revision,
        }


def _reject(code: str, message: str, *, object_id: str = "", hints: tuple[str, ...] = ()) -> None:
    raise CommandRejected(code, message, object_id=object_id, hints=hints)


def _reject_violations(violations: Sequence[Violation], *, object_id: str = "") -> None:
    blocking = errors(list(violations))
    if blocking:
        detail = "; ".join(f"{item.code}: {item.message}" for item in blocking)
        _reject("usage_error", detail, object_id=object_id)


def _require_page(model: SpaceModel, page_id: str) -> PageRecord:
    record = model.pages.get(page_id)
    if record is None:
        _reject("page_not_found", f"Page 不存在：{page_id}", object_id=page_id)
    return record


def _require_file(model: SpaceModel, file_id: str) -> FileRecord:
    record = model.files.get(file_id)
    if record is None:
        _reject("file_not_found", f"File 不存在：{file_id}", object_id=file_id)
    return record


def _check_id(value: str, namespace: str, *, field_name: str) -> str:
    try:
        return validate_id(value, namespace)
    except Exception as exc:
        _reject("usage_error", f"{field_name} 非法：{exc}", object_id=value)


def _append_order(model: SpaceModel, parent_id: str, *, exclude: str | None = None) -> str:
    group = [record for record in children(model, parent_id) if record.page_id != exclude]
    last = group[-1].order if group else None
    try:
        return between_order(last, None)
    except OrderExhausted as exc:
        _reject(
            "order_exhausted",
            str(exc),
            object_id=parent_id,
            hints=("请先对该同级组执行 ReorderPages（重编号）后重试",),
        )
        raise  # pragma: no cover


def _check_order_available(
    model: SpaceModel, parent_id: str, order: str, *, exclude: str | None = None
) -> str:
    try:
        validate_order(order)
    except InvalidOrder as exc:
        _reject("usage_error", str(exc), object_id=parent_id)
    for sibling in children(model, parent_id):
        if sibling.page_id == exclude:
            continue
        if sibling.order == order:
            _reject(
                "invalid_tree",
                f"同级 order 冲突：{order} 已被 {sibling.page_id} 占用",
                object_id=parent_id,
            )
    return order


def _file_position(record: PageRecord, position: int | None) -> int:
    if position is None:
        return len(record.file_ids)
    if position < 0 or position > len(record.file_ids):
        _reject("usage_error", f"position 越界：{position}（0..{len(record.file_ids)}）", object_id=record.page_id)
    return position


def _inbound_file_references(
    model: SpaceModel, file_id: str, *, ignore_owner_page_id: str | None = None
) -> list[str]:
    """文件的外部引用清单（空 = 无引用，可安全删除）。

        `ignore_owner_page_id`：忽略该页 `file_ids` 里的这条成员。
        
    """

    blocked: list[str] = []
    for record in model.relations:
        for raw in (record.source, record.target):
            try:
                ref = parse_reference(raw)
            except InvalidReference:
                blocked.append(f"relation:{record.relation_id}(未解析端点)")
                break
            if ref.kind == KIND_FILE and ref.id == file_id:
                blocked.append(f"relation:{record.relation_id}")
                break
    for record in model.pages.values():
        if file_id in record.file_ids and record.page_id != ignore_owner_page_id:
            blocked.append(f"page:{record.page_id}.file_ids")
        if isinstance(record.content, ast.Document) and file_id in ast.file_ids_in_document(record.content):
            blocked.append(f"page:{record.page_id}.content")
    return blocked


def _alias_claim_conflicts(model: SpaceModel, scope: str, aliases: Sequence[str]) -> list[str]:
    """按 `invariants.alias_claims` 的同一口径检查别名占用。

        `Page.aliases` 没有 scope 字段，按 Space scope 计入；`AliasRecord` 按自身 scope。
        写入面必须与校验面同口径，否则会出现「写入通过、校验报错」的假成功。
        
    """

    claims = alias_claims(model)
    conflicts: list[str] = []
    seen: set[str] = set()
    for alias in aliases:
        if alias in seen:
            conflicts.append(f"{alias!r} 在同一次写入中重复声明")
            continue
        seen.add(alias)
        claimants = claims.get((scope, alias))
        if claimants:
            conflicts.append(f"{alias!r} 已被 {sorted(claimants)} 占用")
    return conflicts


def _with_revision(page: PageRecord, revision: str, **changes: Any) -> PageRecord:
    data = {
        "page_id": page.page_id,
        "parent_id": page.parent_id,
        "order": page.order,
        "title": page.title,
        "content_profile": page.content_profile,
        "content": page.content,
        "file_ids": page.file_ids,
        "aliases": page.aliases,
    }
    data.update(changes)
    return PageRecord(**data, revision=revision)


# ---------------------------------------------------------------------------
# apply_command
# ---------------------------------------------------------------------------


def apply_command(
    model: SpaceModel,
    command: Command,
    *,
    revisions: RevisionSequence | None = None,
    id_source: IdSource | None = None,
) -> tuple[SpaceModel, CommandReceipt]:
    """把一条命令应用到模型，返回 (新模型, 回执)。入参模型不被修改。"""

    revisions = revisions or revision_sequence_for(model)
    id_source = id_source or UlidIdSource()

    def commit(
        new_model: SpaceModel,
        *,
        command_name: str,
        affected: Mapping[str, tuple[str, ...]] | None = None,
        notes: Sequence[str] = (),
    ) -> tuple[SpaceModel, CommandReceipt]:
        revision = revisions.next()
        stamped = replace_space(new_model, revision=revision)
        return stamped, CommandReceipt(
            command=command_name,
            affected=dict(affected or {}),
            notes=tuple(notes),
            model_revision=revision,
        )

    if isinstance(command, CreatePage):
        parent = _require_page(model, command.parent_id)
        page_id = command.page_id or id_source.new_id("page")
        _check_id(page_id, "page", field_name="page_id")
        if page_id in model.pages:
            _reject("duplicate_id", f"PageId 已存在：{page_id}", object_id=page_id)
        alias_payload = tuple(command.aliases)
        conflicts = _alias_claim_conflicts(model, model.space_id, alias_payload)
        if conflicts:
            _reject(
                "alias_conflict",
                f"新建页的别名与既有别名冲突：{'; '.join(conflicts)}",
                object_id=page_id,
            )
        order = command.order if command.order is not None else _append_order(model, parent.page_id)
        if command.order is not None:
            _check_order_available(model, parent.page_id, order)
        record = PageRecord(
            page_id=page_id,
            parent_id=parent.page_id,
            order=order,
            title=command.title,
            content_profile=command.content_profile,
            content=command.content,
            file_ids=(),
            aliases=alias_payload,
            revision=revisions.next(),
        )
        _reject_violations(validate_page(record), object_id=page_id)
        return commit(
            space_model.with_page(model, record),
            command_name="create_page",
            affected={"pages": (page_id,), "parents": (parent.page_id,)},
        )

    if isinstance(command, MovePage):
        record = _require_page(model, command.page_id)
        if record.parent_id is None:
            _reject("invalid_tree", "根页不能移动（单 Space 单根的根固定）", object_id=record.page_id)
        target_parent = _require_page(model, command.new_parent_id)
        if target_parent.page_id == record.page_id:
            _reject("invalid_tree", "不能把页面移到自身之下", object_id=record.page_id)
        blocked = {item.page_id for item in space_model.descendants(model, record.page_id)}
        if target_parent.page_id in blocked:
            _reject(
                "invalid_tree",
                f"移页会形成环：{target_parent.page_id} 是 {record.page_id} 的子孙",
                object_id=record.page_id,
            )
        if command.order is not None:
            order = _check_order_available(
                model, target_parent.page_id, command.order, exclude=record.page_id
            )
        else:
            order = _append_order(model, target_parent.page_id, exclude=record.page_id)
        moved = _with_revision(
            record, revisions.next(), parent_id=target_parent.page_id, order=order
        )
        return commit(
            space_model.with_page(model, moved),
            command_name="move_page",
            affected={
                "pages": (record.page_id,),
                "old_parent": (record.parent_id,) if record.parent_id else (),
                "new_parent": (target_parent.page_id,),
            },
        )

    if isinstance(command, ReorderPages):
        parent = _require_page(model, command.parent_id)
        group = children(model, parent.page_id)
        current_ids = [record.page_id for record in group]
        requested = list(command.ordered_page_ids)
        if len(set(requested)) != len(requested):
            _reject("invalid_tree", "重排集合含重复 PageId", object_id=parent.page_id)
        if set(requested) != set(current_ids):
            _reject(
                "invalid_tree",
                f"重排必须传完整同级集合：现有 {sorted(current_ids)}，传入 {sorted(requested)}",
                object_id=parent.page_id,
            )
        # 显式重排一律重编号：把同级组压缩为等距序列，间隙随之恢复。
        # 契约 Page §2「间隙不足时对该同级组确定性重编号」——这是那条路径的公开入口。
        new_orders = equidistant_orders(len(requested))
        updated = dict(model.pages)
        for page_id, order in zip(requested, new_orders):
            record = updated[page_id]
            if record.order != order:
                updated[page_id] = _with_revision(record, revisions.next(), order=order)
        return commit(
            replace_space(model, pages=updated),
            command_name="reorder_pages",
            affected={"pages": tuple(requested), "parents": (parent.page_id,)},
            notes=("同级 order 已按等距序列重编号（契约 Page §2），间隙恢复可继续间隙插入",),
        )

    if isinstance(command, RenamePage):
        record = _require_page(model, command.page_id)
        if not isinstance(command.title, str):
            _reject("usage_error", "title 必须是字符串", object_id=record.page_id)
        renamed = _with_revision(record, revisions.next(), title=command.title)
        return commit(
            space_model.with_page(model, renamed),
            command_name="rename_page",
            affected={"pages": (record.page_id,)},
        )

    if isinstance(command, WriteContent):
        record = _require_page(model, command.page_id)
        if command.expected_revision is not None and command.expected_revision != record.revision:
            _reject(
                "revision_conflict",
                f"expected_revision={command.expected_revision!r} 与当前 {record.revision!r} 不符",
                object_id=record.page_id,
            )
        if command.content_profile not in CONTENT_PROFILES:
            _reject(
                "usage_error",
                f"content_profile 必须是 {CONTENT_PROFILES} 之一：{command.content_profile!r}",
                object_id=record.page_id,
            )
        candidate = _with_revision(
            record,
            revisions.next(),
            content_profile=command.content_profile,
            content=command.content,
        )
        _reject_violations(validate_page(candidate), object_id=record.page_id)
        return commit(
            space_model.with_page(model, candidate),
            command_name="write_content",
            affected={"pages": (record.page_id,)},
        )

    if isinstance(command, PutFile):
        owner = _require_page(model, command.owner_page_id)
        existing = model.files.get(command.file_id) if command.file_id else None
        file_id = command.file_id or id_source.new_id("file")
        _check_id(file_id, "file", field_name="file_id")
        if existing is None and file_id in model.files:
            _reject("duplicate_id", f"FileId 已存在：{file_id}", object_id=file_id)
        if command.storage is None:
            storage = existing.storage if existing is not None else STORAGE_TEXT
        else:
            if command.storage not in STORAGE_KINDS:
                _reject(
                    "usage_error",
                    f"storage 必须是 {' / '.join(sorted(STORAGE_KINDS))}：{command.storage!r}",
                    object_id=file_id,
                )
            storage = command.storage
        record = FileRecord(
            file_id=file_id,
            owner_page_id=owner.page_id,
            filename=command.filename,
            media_type=command.media_type or DEFAULT_MEDIA_TYPE,
            size=command.size,
            sha256=command.sha256,
            locations=tuple(command.locations),
            revision=revisions.next(),
            locations_note=command.locations_note
            or (None if command.locations else "物理位置由 Backend 落地后回填"),
            source_page_id=existing.source_page_id if existing else None,
            source_revision=existing.source_revision if existing else None,
            projected=existing.projected if existing else False,
            # 存放域：显式声明优先（附件闸门 blob→objects）；缺省沿用既有/新记录 text
            storage=storage,
            # 上游引用坐标：显式给出优先；`clear_ref` 显式清空；缺省沿用既有记录
            ref=(
                command.ref
                if command.ref is not None
                else (
                    None
                    if command.clear_ref
                    else (existing.ref if existing is not None else None)
                )
            ),
            # 逻辑名沿用既有记录（对象条目无物化视图，必须靠它保住 manifest path）
            path=existing.path if existing is not None else None,
        )
        _reject_violations(validate_file(record), object_id=file_id)

        if existing is not None:
            if existing.owner_page_id != owner.page_id:
                _reject(
                    "usage_error",
                    "更新文件不得改归属；移交请用 TransferFile",
                    object_id=file_id,
                )
            return commit(
                space_model.with_file(model, record),
                command_name="put_file",
                affected={"files": (file_id,), "pages": (owner.page_id,)},
            )

        position = _file_position(owner, command.position)
        file_ids = list(owner.file_ids)
        file_ids.insert(position, file_id)
        updated_owner = _with_revision(owner, revisions.next(), file_ids=tuple(file_ids))
        new_model = space_model.with_file(space_model.with_page(model, updated_owner), record)
        return commit(
            new_model,
            command_name="put_file",
            affected={"files": (file_id,), "pages": (owner.page_id,)},
        )

    if isinstance(command, TransferFile):
        record = _require_file(model, command.file_id)
        old_owner = _require_page(model, record.owner_page_id)
        new_owner = _require_page(model, command.new_owner_page_id)
        if new_owner.page_id == old_owner.page_id:
            _reject("usage_error", "新旧 owner 相同，无需移交", object_id=command.file_id)
        old_ids = [item for item in old_owner.file_ids if item != record.file_id]
        position = _file_position(new_owner, command.position)
        new_ids = list(new_owner.file_ids)
        new_ids.insert(position, record.file_id)
        moved_file = FileRecord(
            file_id=record.file_id,
            owner_page_id=new_owner.page_id,
            filename=record.filename,
            media_type=record.media_type,
            size=record.size,
            sha256=record.sha256,
            locations=record.locations,
            revision=revisions.next(),
            locations_note=record.locations_note,
            source_page_id=record.source_page_id,
            source_revision=record.source_revision,
            projected=record.projected,
            # 移交只改归属：存放域与上游引用坐标属于字节事实，不得随移交改变
            storage=record.storage,
            ref=record.ref,
            path=record.path,
        )
        updated_old = _with_revision(old_owner, revisions.next(), file_ids=tuple(old_ids))
        updated_new = _with_revision(new_owner, revisions.next(), file_ids=tuple(new_ids))
        new_model = space_model.with_file(
            space_model.with_page(space_model.with_page(model, updated_old), updated_new),
            moved_file,
        )
        return commit(
            new_model,
            command_name="transfer_file",
            affected={
                "files": (record.file_id,),
                "pages": (old_owner.page_id, new_owner.page_id),
            },
        )

    if isinstance(command, ReorderFileIds):
        record = _require_page(model, command.page_id)
        requested = list(command.file_ids)
        if len(set(requested)) != len(requested):
            _reject("invalid_tree", "重排集合含重复 FileId", object_id=record.page_id)
        if set(requested) != set(record.file_ids):
            _reject(
                "invalid_tree",
                f"重排附属文件必须传完整集合：现有 {list(record.file_ids)}，传入 {requested}",
                object_id=record.page_id,
            )
        updated = _with_revision(record, revisions.next(), file_ids=tuple(requested))
        return commit(
            space_model.with_page(model, updated),
            command_name="reorder_file_ids",
            affected={"pages": (record.page_id,), "files": tuple(requested)},
        )

    if isinstance(command, PromoteFile):
        record = _require_file(model, command.file_id)
        parent = _require_page(model, command.parent_id)
        page_id = command.page_id or id_source.new_id("page")
        _check_id(page_id, "page", field_name="page_id")
        if page_id in model.pages:
            _reject("duplicate_id", f"PageId 已存在：{page_id}", object_id=page_id)
        order = command.order if command.order is not None else _append_order(model, parent.page_id)
        if command.order is not None:
            _check_order_available(model, parent.page_id, order)
        page = PageRecord(
            page_id=page_id,
            parent_id=parent.page_id,
            order=order,
            title=command.title,
            content_profile=command.content_profile,
            content=command.content,
            file_ids=(),
            aliases=(),
            revision=revisions.next(),
        )
        _reject_violations(validate_page(page), object_id=page_id)
        new_model = space_model.with_page(model, page)
        notes = ["原 File 保留；FileId 不会变成 PageId（契约 §6）"]
        if not command.keep_file:
            # 「移除原 File」：先按与 RemoveFileFromPage 相同的前置删文件，再建 Page。
            # 旧实现把 owner 自己 file_ids 里的这条成员也算作引用 → 恒拒。
            blocked = _inbound_file_references(
                new_model, record.file_id, ignore_owner_page_id=record.owner_page_id
            )
            if blocked:
                _reject(
                    "invalid_tree",
                    f"File 仍被引用 {sorted(blocked)}，不得随提升删除（契约 §3 不变量）",
                    object_id=record.file_id,
                )
            owner = _require_page(new_model, record.owner_page_id)
            updated_owner = _with_revision(
                owner, revisions.next(), file_ids=tuple(item for item in owner.file_ids if item != record.file_id)
            )
            new_model = space_model.without_file(space_model.with_page(new_model, updated_owner), record.file_id)
            notes.append("原 File 已删除（无引用，记录与成员同时移除）")
        return commit(
            new_model,
            command_name="promote_file",
            affected={
                "pages": (page_id,),
                "files": (record.file_id,) if command.keep_file else (),
            },
            notes=notes,
        )

    if isinstance(command, ProjectPage):
        record = _require_page(model, command.page_id)
        if command.format != "markdown":
            _reject(
                "capability_unsupported",
                f"core 只提供 markdown 投影（{command.format!r} 需渲染器）",
                object_id=record.page_id,
            )
        notes: list[str] = []
        if isinstance(record.content, ast.Document):
            projection = ast.to_markdown(record.content)
            text = projection.text
            notes.extend(item.detail for item in projection.degradations)
        else:
            text = record.content
        file_id = command.file_id or id_source.new_id("file")
        _check_id(file_id, "file", field_name="file_id")
        if file_id in model.files:
            _reject("duplicate_id", f"FileId 已存在：{file_id}", object_id=file_id)
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        file_record = FileRecord(
            file_id=file_id,
            owner_page_id=record.page_id,
            filename=command.filename or f"{record.page_id}.md",
            media_type="text/markdown",
            size=len(text.encode("utf-8")),
            sha256=digest,
            locations=(),
            revision=revisions.next(),
            locations_note="投影字节由 Backend 落盘后回填 locations（core 不落地）",
            source_page_id=record.page_id,
            source_revision=record.revision,
            projected=True,
        )
        _reject_violations(validate_file(file_record), object_id=file_id)
        position = _file_position(record, command.position)
        file_ids = list(record.file_ids)
        file_ids.insert(position, file_id)
        updated_page = _with_revision(record, revisions.next(), file_ids=tuple(file_ids))
        new_model = space_model.with_file(space_model.with_page(model, updated_page), file_record)
        return commit(
            new_model,
            command_name="project_page",
            affected={"files": (file_id,), "pages": (record.page_id,)},
            notes=("投影不成为正文权威；原 Page 未改内容", *notes),
        )

    if isinstance(command, RemoveFileFromPage):
        record = _require_file(model, command.file_id)
        owner = _require_page(model, record.owner_page_id)
        if record.file_id not in owner.file_ids:
            _reject(
                "invalid_tree",
                f"{owner.page_id} 的 file_ids 未列出该文件（成员由 owner 派生，不得凭空移除）",
                object_id=record.file_id,
            )
        blocked = _inbound_file_references(model, record.file_id, ignore_owner_page_id=owner.page_id)
        if blocked:
            _reject(
                "invalid_tree",
                f"仍被引用 {sorted(blocked)}；不得静默删除被引用文件（契约 §3）",
                object_id=record.file_id,
            )
        remaining = tuple(item for item in owner.file_ids if item != record.file_id)
        updated_owner = _with_revision(owner, revisions.next(), file_ids=remaining)
        new_model = space_model.without_file(space_model.with_page(model, updated_owner), record.file_id)
        return commit(
            new_model,
            command_name="remove_file_from_page",
            affected={"files": (record.file_id,), "pages": (owner.page_id,)},
            notes=("成员与 FileRecord 同时移除：file_ids 是 owner 派生视图，不留无主悬挂",),
        )

    if isinstance(command, AddRelation):
        relation_id = command.relation_id or id_source.new_id("relation")
        _check_id(relation_id, "relation", field_name="relation_id")
        if model.relation(relation_id) is not None:
            _reject("duplicate_id", f"RelationId 已存在：{relation_id}", object_id=relation_id)
        record = RelationRecord(
            relation_id=relation_id,
            source=command.source,
            target=command.target,
            type=command.type,
            anchor=command.anchor,
        )
        _reject_violations(validate_relation(record), object_id=relation_id)
        return commit(
            replace_space(model, relations=model.relations + (record,)),
            command_name="add_relation",
            affected={"relations": (relation_id,)},
        )

    if isinstance(command, RemoveRelation):
        record = model.relation(command.relation_id)
        if record is None:
            _reject("unresolved_reference", f"Relation 不存在：{command.relation_id}", object_id=command.relation_id)
        remaining = tuple(item for item in model.relations if item.relation_id != command.relation_id)
        return commit(
            replace_space(model, relations=remaining),
            command_name="remove_relation",
            affected={"relations": (command.relation_id,)},
            notes=("只移除入口本身；目标对象与端点相同的其他关系不受影响",),
        )

    if isinstance(command, AddAlias):
        record = AliasRecord(scope=command.scope, alias=command.alias, target=command.target)
        _reject_violations(validate_alias(record), object_id=f"{command.scope}:{command.alias}")
        # 与 invariants 同口径：既有 AliasRecord 与 Page.aliases（space scope）都算占用
        conflicts = _alias_claim_conflicts(model, command.scope, (command.alias,))
        if conflicts:
            _reject(
                "alias_conflict",
                f"同一 scope({command.scope}) 内别名已被占用：{'; '.join(conflicts)}",
                object_id=f"{command.scope}:{command.alias}",
            )
        return commit(
            replace_space(model, aliases=model.aliases + (record,)),
            command_name="add_alias",
            affected={"aliases": (f"{command.scope}:{command.alias}",)},
        )

    if isinstance(command, RemoveAlias):
        remaining = tuple(
            item
            for item in model.aliases
            if not (item.scope == command.scope and item.alias == command.alias)
        )
        if len(remaining) == len(model.aliases):
            _reject(
                "unresolved_reference",
                f"Alias 不存在：{command.scope}:{command.alias}",
                object_id=f"{command.scope}:{command.alias}",
            )
        return commit(
            replace_space(model, aliases=remaining),
            command_name="remove_alias",
            affected={"aliases": (f"{command.scope}:{command.alias}",)},
        )

    if isinstance(command, RemovePage):
        record = _require_page(model, command.page_id)
        if record.parent_id is None:
            _reject("invalid_tree", "不能删除根页", object_id=record.page_id)
        kids = children(model, record.page_id)
        if kids:
            _reject(
                "invalid_tree",
                f"仍有子页 {[item.page_id for item in kids]}；基线不含隐式递归删除",
                object_id=record.page_id,
            )
        owned = space_model.files_owned_by(model, record.page_id)
        if owned:
            _reject(
                "invalid_tree",
                f"仍有附属文件 {[item.file_id for item in owned]}；须先移交或显式删除",
                object_id=record.page_id,
            )
        # 入边判定：解析端点后比对 PageId，**不做前缀匹配**。
        # 自环 page_a → page_a 也是入边：引用仍在，不能删。
        inbound: list[str] = []
        outbound_ids: list[str] = []
        for item in model.relations:
            try:
                target = parse_reference(item.target)
            except InvalidReference:
                # 端点不可解析（unresolved）：保守拦截，不假设它不指向本页
                inbound.append(item.relation_id)
                continue
            if target.kind == KIND_PAGE and target.id == record.page_id:
                inbound.append(item.relation_id)
                continue
            try:
                source = parse_reference(item.source)
            except InvalidReference:
                continue
            if source.kind == KIND_PAGE and source.id == record.page_id:
                outbound_ids.append(item.relation_id)
        if inbound:
            _reject(
                "invalid_tree",
                f"仍被关系引用 {sorted(inbound)}；不得静默删除被引用对象",
                object_id=record.page_id,
            )
        alias_refs: list[str] = []
        for item in model.aliases:
            try:
                ref = parse_reference(item.target)
            except InvalidReference:
                alias_refs.append(f"{item.scope}:{item.alias}")
                continue
            if ref.kind == KIND_PAGE and ref.id == record.page_id:
                alias_refs.append(f"{item.scope}:{item.alias}")
        if alias_refs:
            _reject(
                "invalid_tree",
                f"仍被 alias 指向 {sorted(alias_refs)}",
                object_id=record.page_id,
            )
        outbound = tuple(item for item in model.relations if item.relation_id in set(outbound_ids))
        new_model = space_model.without_page(
            replace_space(model, relations=tuple(item for item in model.relations if item not in outbound)),
            record.page_id,
        )
        return commit(
            new_model,
            command_name="remove_page",
            affected={"pages": (record.page_id,), "relations": tuple(item.relation_id for item in outbound)},
            notes=("显式叶子删除：仅清理该页的出边关系，入边引用必须先人工处理",),
        )

    _reject("usage_error", f"未知命令类型：{type(command).__name__}")
    raise AssertionError("unreachable")  # pragma: no cover
