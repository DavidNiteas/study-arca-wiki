"""契约 §2–§8 的目录布局映射（纯布局：读一页/写一页/引用解析）。

稳定布局（契约 §2）：

```text
<space-root>/
├── .wiki/
│   ├── space.json          # wiki-space/v2
│   ├── relations.json      # 独立 Relation 才登记（可省略）
│   ├── aliases.json        # 独立 AliasRecord
│   └── catalog.json        # 派生校验缓存
├── __page__.json               # 根 Page 元信息（根目录既是挂载点也是根 Page）
├── __index__.md                # Plain 权威 / Rich 可读投影
├── __content__.json            # Rich 权威（可选）
├── __files__/
│   └── manifest.json       # 文本域清单：wiki-files/v1（纯文本）/ v2（条目增 storage+ref）
│   └── objects/ab/cd/<sha256>  # Page 自持对象（字节域，不进 git；manifest 声明 storage=objects）
└── <child-slug>/…          # 子 Page 直接位于父目录下，无 children/ 层级
```

三条铁律在本模块的执行点：

1. **路径不是 ID**：`__page__.json` 里没有路径；`parent_id` 由物理父目录派生、不回写。
   `page_paths` 只是「当前绑定」，改名/移位不改变 PageId（契约 §1/§4）。
2. **一个 Page 一个正文权威**：Plain 只认 `__index__.md`，Rich 只认 `__content__.json`；
   另一个文件存在即报错（Plain 带 `__content__.json`）或当投影（Rich 的 `__index__.md`）。
   缺权威文件是**结构错误**，绝不按空正文吞掉。
3. **引用是逻辑 ID**：规范交换形式 `wiki://page/<id>` / `wiki://page/<id>#<anchor>` /
   `wiki://file/<id>`；core 内部用 `page:`/`file:`/`block:`，两边在此互转。
   本地相对链接在**读取时**解析成逻辑 ID，解析不到的保留原文并报告（绝不改写用户字节）。

写路径不在这里落地（那是 `backend.save_space` 的事），本模块只把模型渲染成
「逻辑相对路径 → 字节」的字典，方便先暂存后发布（§12.2）。

"""

from __future__ import annotations

import json
import posixpath
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Sequence

from ...core.content import ast
from ...core.content.alias import AliasRecord
from ...core.content.file import (
    DEFAULT_MEDIA_TYPE,
    STORAGE_KINDS as FILE_STORAGE_KINDS,
    STORAGE_OBJECTS as FILE_STORAGE_OBJECTS,
    STORAGE_TEXT as FILE_STORAGE_TEXT,
    FileRecord,
    is_valid_sha256,
)
from ...core.content.page import PROFILE_PLAIN, PROFILE_RICH
from ...core.content.relation import RelationRecord
from ...core.errors import Violation
from ...core.space.model import SpaceModel, children
from ... import fsops
from .errors import Notice, StructureError, notice

# ---------------------------------------------------------------------------
# 布局常量与 schema
# ---------------------------------------------------------------------------

SPACE_DIR = ".wiki"
SPACE_META_NAME = "space.json"
RELATIONS_NAME = "relations.json"
ALIASES_NAME = "aliases.json"
PAGE_META_NAME = "__page__.json"
PLAIN_BODY_NAME = "__index__.md"
RICH_BODY_NAME = "__content__.json"
#: 项目根页的机器身份文件（由 arca 写入；wiki 只作为「允许的非 Page 条目」）。
PROJECT_RECORD_NAME = "__record__.json"
FILES_DIR = "__files__"
FILES_MANIFEST_NAME = "manifest.json"
#: 业务缓存目录（页面根，与 `__files__/` 并列；不进 git / manifest / 完整性判定）。
CACHE_DIR = "__cache__"
#: 临时目录（页面根，与 `__files__/` 并列；gitignored，按时间过期自动清理）。
TEMP_DIR = "__temp__"
#: 页面根下的固有结构统一用 `__xxx__`：扫描按前缀+后缀跳过，不再维护旁区名单。
NON_PAGE_DIR_PREFIX = "__"
NON_PAGE_DIR_SUFFIX = "__"
#: 折叠锚点（version-chain M1-D）：`<page>/__files__/folds.json`，进 git（文本域）
FOLDS_NAME = "folds.json"

#: Rich 页人工稿的归档名：`save_space` 检测到投影漂移时把旧稿原字节挪到这里。
#: **纯人工存档**：不参与任何校验、不被读回、不被 prune。
MANUAL_ARCHIVE_NAME = "__index__.manual.md"

SPACE_SCHEMA = "wiki-space/v2"
PAGE_SCHEMA = "wiki-page/v1"
#: v1：只有文本域的清单（每条 = __files__/<path> 一处物理字节）
FILES_SCHEMA_V1 = "wiki-files/v1"
FILES_SCHEMA = FILES_SCHEMA_V1
#: v2（version-chain M1）：条目增 `storage`（text|objects）与 `ref`（上游引用坐标）。
#: **只有真正用到 objects/ref 的页才写 v2**；文本-only 页继续写 v1，减小既有面冲击。
FILES_SCHEMA_V2 = "wiki-files/v2"
FILES_SCHEMAS = frozenset({FILES_SCHEMA_V1, FILES_SCHEMA_V2})

#: 条目字节的存放域（manifest `storage` 字段；词汇表由 core 的 FileRecord 定义）
STORAGE_TEXT = FILE_STORAGE_TEXT
STORAGE_OBJECTS = FILE_STORAGE_OBJECTS
STORAGE_KINDS = FILE_STORAGE_KINDS

#: Page 自持对象区（`<page>/__files__/objects/ab/cd/<sha256>`；不进 git，零跨页去重）
OBJECTS_DIR_NAME = "objects"
#: `relations.json` / `aliases.json` 的 schema 契约未命名，本实现自定
RELATIONS_SCHEMA = "wiki-relations/v1"
ALIASES_SCHEMA = "wiki-aliases/v1"

#: 页面目录里允许出现的固定条目（其余名字要报告）
KNOWN_PAGE_ENTRIES: frozenset[str] = frozenset(
    {
        PAGE_META_NAME,
        PLAIN_BODY_NAME,
        RICH_BODY_NAME,
        FILES_DIR,
        CACHE_DIR,
        TEMP_DIR,
        MANUAL_ARCHIVE_NAME,
        PROJECT_RECORD_NAME,
    }
)

#: 默认正文 Profile（`space.json` 的 `default_content_profile` 缺省值）
DEFAULT_PROFILE = PROFILE_PLAIN

#: manifest 里的媒体类型缺省值（未知不猜）
DEFAULT_FILE_MEDIA_TYPE = DEFAULT_MEDIA_TYPE

CANONICAL_SCHEME = "wiki://"


# ---------------------------------------------------------------------------
# JSON（字节级稳定：UTF-8 + LF + 结尾换行）
# ---------------------------------------------------------------------------


def dump_json(data: Any) -> bytes:
    """规范 JSON 字节：`ensure_ascii=False`、缩进 2、**结尾一个 `\n`**、绝无 `\r`。

        必须走字节而不是 `open(..., "w")`：文本模式在 Windows 上会把 `\n` 翻成 `\r\n`，
        破坏跨平台字节稳定。
        
    """

    return (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def parse_json(data: bytes, *, subject: str) -> Any:
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise StructureError(
            "invalid_tree", "invalid_json", f"JSON 无法解析：{exc}", subject=subject
        ) from exc


def decode_text(data: bytes, *, subject: str) -> tuple[str, tuple[Notice, ...]]:
    """UTF-8 解码 + 换行归一（CRLF/CR → LF），归一化要报告，不静默。"""

    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise StructureError(
            "invalid_tree",
            "invalid_utf8",
            f"正文不是合法 UTF-8（{exc}）：请用 UTF-8 保存该文件",
            subject=subject,
        ) from exc
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    notices: tuple[Notice, ...] = ()
    if normalized != text:
        notices = (notice("line_ending_normalized", "正文含 CR/CRLF，读取时按 LF 归一（未改动磁盘字节）", subject),)
    return normalized, notices


# ---------------------------------------------------------------------------
# 元信息记录
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SpaceMeta:
    """`.wiki/space.json`（契约 §3）。"""

    space_id: str
    root_page_id: str
    default_content_profile: str = DEFAULT_PROFILE

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": SPACE_SCHEMA,
            "space_id": self.space_id,
            "root_page_id": self.root_page_id,
            "default_content_profile": self.default_content_profile,
        }


@dataclass(frozen=True)
class PageMeta:
    """`__page__.json`（契约 §4）。**没有** parent_id 字段：父由物理位置派生。"""

    page_id: str
    title: str = ""
    order: str = "000000"
    content_profile: str = DEFAULT_PROFILE
    aliases: tuple[str, ...] = ()
    extras: tuple[str, ...] = ()
    #: 生成视图标记
    generated: bool = False

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "schema": PAGE_SCHEMA,
            "page_id": self.page_id,
            "title": self.title,
            "order": self.order,
            "content_profile": self.content_profile,
            "aliases": list(self.aliases),
        }
        if self.generated:
            data["generated"] = True
        return data


#: `__page__.json` 的已知字段（`extras` 判定的基准；含只在 True 时出现的 `generated`）
PAGE_META_KEYS: frozenset[str] = frozenset(
    {"schema", "page_id", "title", "order", "content_profile", "aliases", "generated"}
)



@dataclass(frozen=True)
class ManifestEntry:
    """`__files__/manifest.json` 的一条（契约 §6）。`path` 是相对 `__files__/` 的路径。

    v2 增两个字段（version-chain 01 §7 OP-1/OP-4）：

    - `storage`：`text`（字节在 `__files__/<path>`，v1 语义）或 `objects`
      （权威字节在 Page 自持对象区 `__files__/objects/ab/cd/<sha256>`，`__files__/<path>` 只是物化视图）。
    - `ref`：`None`（自有字节）或上游引用坐标 `{project, page, sha256, commit}`
      （fork 得来的节点：数据不属于本 Page，只在 verify 里标 `reference-only`）。

    **文本-only 条目序列化时绝不写这两个键**，因此文本页的 manifest 字节与 v1 完全一致。
    """

    file_id: str
    path: str
    media_type: str
    sha256: str
    size: int
    storage: str = STORAGE_TEXT
    ref: Mapping[str, str] | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "file_id": self.file_id,
            "path": self.path,
            "media_type": self.media_type,
            "sha256": self.sha256,
            "size": self.size,
        }
        if self.storage != STORAGE_TEXT:
            data["storage"] = self.storage
        if self.ref is not None:
            data["ref"] = dict(self.ref)
        return data

    @property
    def uses_objects(self) -> bool:
        return self.storage == STORAGE_OBJECTS


@dataclass(frozen=True)
class BodyRead:
    """一页正文的读取结果（含「读到了什么权威」与解析诊断）。

    `violations`：正文本身可读、但**附带**的结构问题（例如 Rich 页的可选投影不可读）。
    这类问题不该把整页判死（AST 才是权威），但也不能只当 notice——契约 §12.3 要求
    「必要字节不可读须单列错误」。
    """

    content: str | ast.Document
    authority: str
    notices: tuple[Notice, ...] = ()
    link_resolutions: tuple[tuple[str, str | None], ...] = ()
    violations: tuple[Violation, ...] = ()


@dataclass(frozen=True)
class PageDir:
    """扫描到的一个页面目录。`relative` 为空串表示 Space 根（根页）。"""

    relative: str
    path: str
    parent_relative: str | None
    name: str

    @property
    def is_root(self) -> bool:
        return self.relative == ""


@dataclass
class ScanResult:
    page_dirs: list[PageDir] = field(default_factory=list)
    notices: list[Notice] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Space 级 .gitignore
# ---------------------------------------------------------------------------

#: Space 根 `.gitignore` 文件名
SPACE_GITIGNORE_NAME = ".gitignore"

#: 受管规则行（非注释）——存在性检查与增量补齐的唯一事实源（顺序即追加顺序）。
#: `.wiki/objects/`、`.wiki/trash/` 是**存量护栏**：Space 级旧对象池已不再写入，但 M4
#: 迁移前的老实例可能仍有真字节；不忽略就会在 git-init 后被提交（blob 绝不进 git）。
_SPACE_GITIGNORE_RULES: tuple[str, ...] = (
    ".wiki/objects/",
    ".wiki/trash/",
    "**/__files__/objects/",
    "**/__cache__/",
    "**/__temp__/",
    ".wiki/.stage-*",
    ".wiki/catalog.json",
)

#: 增量补齐时插入的受管标记（便于 M4 迁移后统一清理；不参与规则匹配）。
_MANAGED_MARKER = "# --- arca-wiki managed（增量补齐；M4 迁移后清理）---"

#: 新建 Space 时写入的完整规则：只忽略字节域与受管暂存；正文/清单/索引都是文本域。
#: `**/__files__/objects/` 用 `**/` 前缀匹配**任意目录深度**（含 0 层），因此一条规则同时
#: 覆盖根 Page `<space>/__files__/objects/` 与子 Page `<page>/__files__/objects/`；对象区里的
#: 暂存文件 `.stage-*` 也随目录一并忽略。
SPACE_GITIGNORE_BYTES = (
    "# --- arca-wiki managed（01 §2.4 三级体系）---\n"
    "# 存量护栏（M4 迁移完成后删除）：Space 级旧对象池不再写入，但迁移期实例可能仍有字节\n"
    ".wiki/objects/\n"
    ".wiki/trash/\n"
    "# Page 自持对象区（version-chain M1）：字节域不进 git；`**/` = 任意深度，\n"
    "# 根 Page 与子 Page 同时覆盖；对象区内暂存文件 `.stage-*` 随目录一并忽略。\n"
    "**/__files__/objects/\n"
    "# 业务缓存与临时区（页面根；无 manifest、不参与完整性）\n"
    "**/__cache__/\n"
    "**/__temp__/\n"
    "# 受管写入的暂存文件（同卷 os.replace 发布；崩溃后可能残留）\n"
    ".wiki/.stage-*\n"
    "# 派生校验缓存：含本机 mtime_ns，跨机器无意义；可删，全量校验自动重建\n"
    ".wiki/catalog.json\n"
).encode("utf-8")

#: `ensure_space_gitignore` 的三态
GITIGNORE_CREATED = "created"
GITIGNORE_UPDATED = "updated"
GITIGNORE_KEPT = "kept"


@dataclass(frozen=True)
class GitignoreReport:
    """一次 `.gitignore` 保障的结果。

    - `created`：原先没有文件，写入完整受管规则；
    - `updated`：已有文件但缺受管规则，已**增量追加**缺的行（`added` 列出补了哪些）；
    - `kept`：受管规则齐全，未写任何字节（幂等）。
    """

    status: str
    added: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {"status": self.status, "added": list(self.added)}


def _managed_present(lines: Iterable[str]) -> frozenset[str]:
    """已有文件里「已在位」的受管规则行（忽略空行与注释，按 stripped 精确比对）。"""

    present: set[str] = set()
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        present.add(stripped)
    return frozenset(present)


def ensure_space_gitignore(root: str) -> GitignoreReport:
    """保障 Space 根 `.gitignore` 含全部受管规则；**增量合并，幂等**。

    - 文件不存在 → 写完整模板（`created`）；
    - 文件已存在 → 逐条检查受管规则，缺的**追加**到末尾（`updated` + `added`），
      用户已写内容与顺序原样保留；补齐后第二次调用 `kept`，不产生任何字节变化；
    - 追加时沿用文件既有行尾（CRLF 文件不会混入裸 LF）。
    """

    relative = SPACE_GITIGNORE_NAME
    try:
        existing = fsops.read_guarded(root, relative).data
    except fsops.PathGuardError as exc:
        if exc.code != fsops.E_PATH_MISSING:
            raise
        fsops.write_guarded(root, relative, SPACE_GITIGNORE_BYTES)
        return GitignoreReport(GITIGNORE_CREATED, _SPACE_GITIGNORE_RULES)

    text = existing.decode("utf-8", errors="surrogateescape")
    present = _managed_present(text.splitlines())
    missing = tuple(rule for rule in _SPACE_GITIGNORE_RULES if rule not in present)
    if not missing:
        return GitignoreReport(GITIGNORE_KEPT)

    newline = "\r\n" if "\r\n" in text else "\n"
    block = [_MANAGED_MARKER, *missing]
    addition = newline.join(block) + newline
    if text and not text.endswith("\n"):
        addition = newline + addition
    updated = (text + addition).encode("utf-8", errors="surrogateescape")
    fsops.write_guarded(root, relative, updated)
    return GitignoreReport(GITIGNORE_UPDATED, missing)


# ---------------------------------------------------------------------------
# Space / Page 元信息读写
# ---------------------------------------------------------------------------


def space_meta_rel() -> str:
    return f"{SPACE_DIR}/{SPACE_META_NAME}"


def page_meta_rel(page_rel: str) -> str:
    return fsops.join_relative(page_rel, PAGE_META_NAME)


def plain_body_rel(page_rel: str) -> str:
    return fsops.join_relative(page_rel, PLAIN_BODY_NAME)


def rich_body_rel(page_rel: str) -> str:
    return fsops.join_relative(page_rel, RICH_BODY_NAME)


def files_dir_rel(page_rel: str) -> str:
    return fsops.join_relative(page_rel, FILES_DIR)


def cache_dir_rel(page_rel: str) -> str:
    """业务缓存的相对路径：`<page>/__cache__`（gitignored，不进 manifest）。"""

    return fsops.join_relative(page_rel, CACHE_DIR)


def temp_dir_rel(page_rel: str) -> str:
    """临时区的相对路径：`<page>/__temp__`（gitignored，自动过期）。"""

    return fsops.join_relative(page_rel, TEMP_DIR)


def objects_dir_rel(page_rel: str) -> str:
    """Page 自持对象区的相对路径：`<page>/__files__/objects`（单一所有者，零跨页去重）。"""

    return fsops.join_relative(page_rel, FILES_DIR, OBJECTS_DIR_NAME)


def manifest_rel(page_rel: str) -> str:
    return fsops.join_relative(page_rel, FILES_DIR, FILES_MANIFEST_NAME)


def folds_rel(page_rel: str) -> str:
    """折叠锚点的相对路径：`<page>/__files__/folds.json`（文本域，进 git）。"""

    return fsops.join_relative(page_rel, FILES_DIR, FOLDS_NAME)


def manual_archive_rel(page_rel: str) -> str:
    """Rich 页人工稿的归档位置（同一页面目录下）。"""

    return fsops.join_relative(page_rel, MANUAL_ARCHIVE_NAME)


def read_bytes_required(root: str, relative: str, *, subject: str = "") -> bytes:
    """读一段**必须可读**的受管字节；不可读 ≠ 不存在，所以单列错误码。

        D7：云占位（`E_OFFLINE_PLACEHOLDER`）、悬空链接、权限不足等
        `PathGuardError` 必须在**这一层**转成 `StructureError(bytes_unavailable)`，
        否则一次 OneDrive 占位就让整棵树的 load 崩掉——而契约 §12.3 要求
        「结构错误或必要字节不可读须单列错误，不能靠一致性等级洗掉」。
        
    """

    try:
        return fsops.read_guarded(root, relative).data
    except fsops.PathGuardError as exc:
        raise StructureError(
            "invalid_tree",
            "bytes_unavailable",
            f"必要字节不可读（{exc.code}）：{relative}；不可读不等于不存在，"
            "请先让字节可用（云占位请设为「始终保留在此设备」）后重扫",
            subject=subject or relative,
        ) from exc


def read_space_meta(root: str) -> SpaceMeta:
    """读 Space 元信息；缺文件/形状错都是结构错误（不猜默认值）。"""

    relative = space_meta_rel()
    try:
        payload = fsops.read_guarded(root, relative).data
    except fsops.PathGuardError as exc:
        # 缺失与「不可读」要分开报：占位/权限问题不是「这个 Space 不存在」
        if exc.code == fsops.E_PATH_MISSING:
            raise StructureError(
                "invalid_tree",
                "missing_space_meta",
                f"缺少 {relative}（Space 挂载点必须有 wiki-space/v2）：{exc.code}",
                subject=relative,
            ) from exc
        raise StructureError(
            "invalid_tree",
            "bytes_unavailable",
            f"{relative} 存在但不可读（{exc.code}）：不可读不等于不存在",
            subject=relative,
        ) from exc
    data = parse_json(payload, subject=relative)
    if not isinstance(data, Mapping):
        raise StructureError("invalid_tree", "invalid_space_meta", "space.json 必须是对象", subject=relative)
    schema = data.get("schema")
    if schema != SPACE_SCHEMA:
        raise StructureError(
            "invalid_tree",
            "unsupported_schema",
            f"space.json 的 schema 必须是 {SPACE_SCHEMA}，实际 {schema!r}",
            subject=relative,
        )
    space_id = data.get("space_id")
    root_page_id = data.get("root_page_id")
    if not isinstance(space_id, str) or not space_id:
        raise StructureError("invalid_tree", "invalid_space_meta", "space.json 缺 space_id", subject=relative)
    if not isinstance(root_page_id, str) or not root_page_id:
        raise StructureError(
            "invalid_tree", "invalid_space_meta", "space.json 缺 root_page_id", subject=relative
        )
    return SpaceMeta(
        space_id=space_id,
        root_page_id=root_page_id,
        default_content_profile=str(data.get("default_content_profile") or DEFAULT_PROFILE),
    )


def read_page_meta(root: str, relative: str) -> PageMeta:
    """读一个页面目录的 `__page__.json`。"""

    subject = page_meta_rel(relative)
    try:
        payload = fsops.read_guarded(root, subject).data
    except fsops.PathGuardError as exc:
        if exc.code == fsops.E_PATH_MISSING:
            raise StructureError(
                "invalid_tree",
                "missing_page_meta",
                f"页面目录缺 {PAGE_META_NAME}：{relative or '<root>'}（每个页面目录必须包含它）",
                subject=subject,
            ) from exc
        raise StructureError(
            "invalid_tree",
            "bytes_unavailable",
            f"{PAGE_META_NAME} 存在但不可读（{exc.code}）：不可读不等于不存在",
            subject=subject,
        ) from exc
    data = parse_json(payload, subject=subject)
    if not isinstance(data, Mapping):
        raise StructureError("invalid_tree", "invalid_page_meta", "__page__.json 必须是对象", subject=subject)
    schema = data.get("schema")
    if schema != PAGE_SCHEMA:
        raise StructureError(
            "invalid_tree",
            "unsupported_schema",
            f"__page__.json 的 schema 必须是 {PAGE_SCHEMA}，实际 {schema!r}",
            subject=subject,
        )
    page_id = data.get("page_id")
    if not isinstance(page_id, str) or not page_id:
        raise StructureError("invalid_tree", "invalid_page_meta", "__page__.json 缺 page_id", subject=subject)
    title = data.get("title", "")
    order = data.get("order", "000000")
    profile = data.get("content_profile", DEFAULT_PROFILE)
    raw_aliases = data.get("aliases") or []
    if not isinstance(raw_aliases, Sequence) or isinstance(raw_aliases, (str, bytes)):
        raise StructureError(
            "invalid_tree", "invalid_page_meta", "__page__.json 的 aliases 必须是字符串数组", subject=subject
        )
    aliases = tuple(str(item) for item in raw_aliases)
    raw_generated = data.get("generated", False)
    if not isinstance(raw_generated, bool):
        raise StructureError(
            "invalid_tree",
            "invalid_page_meta",
            f"__page__.json 的 generated 必须是布尔值：{raw_generated!r}",
            subject=subject,
        )
    extras = tuple(sorted(set(data) - PAGE_META_KEYS))
    return PageMeta(
        page_id=page_id,
        title=str(title),
        order=str(order),
        content_profile=str(profile),
        aliases=aliases,
        extras=extras,
        generated=raw_generated,
    )


# ---------------------------------------------------------------------------
# 正文读写（双 Profile）
# ---------------------------------------------------------------------------


def read_body(
    root: str,
    relative: str,
    profile: str,
    *,
    page_id: str = "",
    page_index: Mapping[str, str] | None = None,
    file_index: Mapping[tuple[str, str], str] | None = None,
) -> BodyRead:
    """读正文权威；缺权威/多权威都是结构错误（契约 §2）。"""

    subject = relative or "<root>"
    plain_rel = plain_body_rel(relative)
    rich_rel = rich_body_rel(relative)
    plain_exists = _exists(root, plain_rel)
    rich_exists = _exists(root, rich_rel)

    if profile == PROFILE_PLAIN:
        if not plain_exists:
            raise StructureError(
                "invalid_tree",
                "missing_content_authority",
                f"Plain 页缺正文权威 {PLAIN_BODY_NAME}：{subject}（空正文也要有空 __index__.md）",
                subject=subject,
            )
        if rich_exists:
            raise StructureError(
                "invalid_tree",
                "multiple_content_authority",
                f"Plain 页出现了第二份正文权威 {RICH_BODY_NAME}：{subject}"
                "（一个 Page 只有一个正文权威；要转 Rich 请改 content_profile）",
                subject=subject,
            )
        text, notices = decode_text(
            read_bytes_required(root, plain_rel, subject=subject), subject=plain_rel
        )
        resolutions, link_notices = _scan_plain_links(
            text, relative, page_id, page_index, file_index, root
        )
        return BodyRead(
            content=text,
            authority=PLAIN_BODY_NAME,
            notices=notices + link_notices,
            link_resolutions=resolutions,
        )
    if profile == PROFILE_RICH:
        if not rich_exists:
            raise StructureError(
                "invalid_tree",
                "missing_content_authority",
                f"Rich 页缺正文权威 {RICH_BODY_NAME}：{subject}（空正文也要有空 blocks 数组）",
                subject=subject,
            )
        data = parse_json(
            read_bytes_required(root, rich_rel, subject=subject), subject=rich_rel
        )
        try:
            document = ast.document_from_dict(data)
        except (ValueError, TypeError, KeyError) as exc:
            raise StructureError(
                "invalid_tree", "invalid_content_json", f"__content__.json 非法：{exc}", subject=rich_rel
            ) from exc
        notices: list[Notice] = []
        extra_violations: list[Violation] = []
        if plain_exists:
            try:
                projection, extra = _check_projection(root, plain_rel, document, subject)
            except StructureError as exc:
                if exc.detail_code != "bytes_unavailable":
                    raise
                # 可选投影读不到：AST 仍是权威，页不判死，但错误必须单列
                extra_violations.append(exc.to_violation())
                extra = ()
            notices.extend(extra)
        return BodyRead(
            content=document,
            authority=RICH_BODY_NAME,
            notices=tuple(notices),
            violations=tuple(extra_violations),
        )

    raise StructureError(
        "invalid_tree", "invalid_content_profile", f"未知 content_profile：{profile!r}", subject=subject
    )


def projection_matches(stored: str, document: ast.Document) -> bool:
    """存储的投影文本是否与 AST 的 Markdown 投影一致。

    **这是全仓唯一的漂移判定口径**：load 的 `_check_projection` 与 save 的
    `_manual_projection_archives` 都必须走它，禁止第二份比较实现。

    两条约定：

    1. 输入 `stored` 必须已经过 `decode_text`（UTF-8 解码 + CRLF/CR → LF 归一），
       否则「用记事本另存成 CRLF」会再次被当成语义差异（N1 核销项）。
    2. 两侧都 `strip()`：首尾空行/空白不是投影语义的一部分。少了这一步，load 与 save
       会对同一份文件给出相反结论（load 说无漂移、save 说漂移并多存一份人工稿）。
    """

    return stored.strip() == ast.to_markdown(document).text.strip()


def _check_projection(
    root: str, plain_rel: str, document: ast.Document, subject: str
) -> tuple[str, tuple[Notice, ...]]:
    """Rich 页的 `__index__.md` 只是投影：与 AST 投影不一致就报告，**原 AST 不变**。

    投影读不到（云占位/权限）时转 `bytes_unavailable`——但不能因此判整页非法：
    `__index__.md` 是**可选**投影，所以这里降级为「报错 + 不比较」，由 `read_body` 决定
    （见 `read_body` 里对 `bytes_unavailable` 的处理）。
    """

    stored, notices = decode_text(
        read_bytes_required(root, plain_rel, subject=subject), subject=plain_rel
    )
    projection = ast.to_markdown(document)
    expected = projection.text
    extras: list[Notice] = list(notices)
    for degradation in projection.degradations:
        extras.append(
            notice(
                "projection_degraded",
                f"投影本身有损（{degradation.kind}）：{degradation.detail}",
                subject,
            )
        )
    if not projection_matches(stored, document):
        extras.append(
            notice(
                "projection_drift",
                f"{PLAIN_BODY_NAME} 与 __content__.json 的投影不一致（人工稿未覆盖，AST 仍是唯一权威）",
                subject,
            )
        )
    return expected, tuple(extras)


_LEGACY_MARKER_RE = re.compile(r"<!-- legacy:[a-z][a-z0-9_-]*:[A-Za-z0-9._-]+ -->")


def _is_legacy_marker_only(item: Any) -> bool:
    """迁移器写入的 ``<!-- legacy:domain:id -->`` 标记不算声明外语法。

    精确豁免：只认「整段就是该注释」的 raw HTML（行首整行或行内整段 HTML）；
    其他 HTML 注释/标签仍按 ``degraded_syntax`` 报告。
    """

    if getattr(item, "kind", "") not in ("raw_html", "raw_html_inline"):
        return False
    detail = str(getattr(item, "detail", "") or "")
    match = _LEGACY_MARKER_RE.search(detail)
    if match is None:
        return False
    return detail[match.end():].strip() == ""


def _scan_plain_links(
    text: str,
    page_rel: str,
    page_id: str,
    page_index: Mapping[str, str] | None,
    file_index: Mapping[tuple[str, str], str] | None,
    root: str | None = None,
) -> tuple[tuple[tuple[str, str | None], ...], tuple[Notice, ...]]:
    """Plain 正文的重新解析（§12.1 第 3 行）：声明外语法必须进报告，原文不丢弃。

    这里用 core 的 `convert_markdown` 当**诊断器**：它给出的 degradations 就是
    「超出无损子集」的准确清单（Raw HTML / 数学 / 行内图片 / frontmatter…），
    而解析出的 `Link` inline 正好用来做本地相对链接的解析。
    """

    conversion = ast.convert_markdown(text)
    notices: list[Notice] = [
        notice(
            "degraded_syntax",
            f"声明外语法（{item.kind}）：{item.detail}（原文保留，未丢弃）",
            page_id or page_rel or "<root>",
        )
        for item in conversion.degradations
        if not _is_legacy_marker_only(item)
    ]
    resolutions: list[tuple[str, str | None]] = []
    for target in ast.link_targets(conversion.document):
        resolution = resolve_link(
            target,
            from_page=page_rel,
            page_index=page_index,
            file_index=file_index,
            root=root,
        )
        resolutions.append((target, resolution.canonical))
        if resolution.kind == "unresolved":
            notices.append(
                notice("unresolved_local_link", f"本地链接未解析（原文保留）：{target}", page_id or page_rel)
            )
    return tuple(resolutions), tuple(notices)


# ---------------------------------------------------------------------------
# manifest / relations / aliases
# ---------------------------------------------------------------------------

#: v2 条目 `ref` 的字段表（上游引用坐标；顺序即诊断信息里的顺序）
MANIFEST_REF_KEYS: tuple[str, ...] = ("project", "page", "sha256", "commit")


def _parse_manifest_ref(raw: Any, subject: str, index: int) -> dict[str, str] | None:
    """解析 manifest v2 条目里的 `ref`：`None` 或 `{project,page,sha256,commit}`。

    fail-closed：形状不对一律 `invalid_files_manifest`（不在读路径上做「猜」）。
    """

    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise StructureError(
            "invalid_tree",
            "invalid_files_manifest",
            f"files[{index}] 的 ref 必须是对象或 null，实际 {type(raw).__name__}",
            subject=subject,
        )
    missing = [key for key in MANIFEST_REF_KEYS if key not in raw]
    extra = sorted(set(raw) - set(MANIFEST_REF_KEYS))
    if missing or extra:
        raise StructureError(
            "invalid_tree",
            "invalid_files_manifest",
            f"files[{index}] 的 ref 字段不符（缺 {missing}，多 {extra}）："
            f"必须是 {list(MANIFEST_REF_KEYS)}",
            subject=subject,
        )
    parsed: dict[str, str] = {}
    for key in MANIFEST_REF_KEYS:
        value = raw[key]
        if not isinstance(value, str) or not value:
            raise StructureError(
                "invalid_tree",
                "invalid_files_manifest",
                f"files[{index}] 的 ref.{key} 必须是非空字符串：{value!r}",
                subject=subject,
            )
        parsed[key] = value
    return parsed


def read_manifest(root: str, page_rel: str) -> tuple[tuple[ManifestEntry, ...], tuple[Notice, ...]]:
    """读 `__files__/manifest.json`（只看声明，不验字节——验字节要读文件，由 backend 做）。

    **v1 与 v2 都接受**：v1 条目没有 `storage`/`ref`，按 `storage=text`、`ref=None` 解读；
    v2 条目按声明读取。**v1 条目夹带 v2 字段 → `invalid_files_manifest`（fail-closed）**：
    版本号与内容必须一致，否则只认 v1 的读者会把对象字节当文本域静默处理。
    未知 schema 一律 `unsupported_schema`（不猜）。
    """

    relative = manifest_rel(page_rel)
    if not _exists(root, relative):
        return (), ()
    data = parse_json(read_bytes_required(root, relative), subject=relative)
    if not isinstance(data, Mapping):
        raise StructureError("invalid_tree", "invalid_files_manifest", "manifest.json 必须是对象", subject=relative)
    schema = data.get("schema")
    if schema not in FILES_SCHEMAS:
        raise StructureError(
            "invalid_tree",
            "unsupported_schema",
            f"manifest schema 必须是 {' / '.join(sorted(FILES_SCHEMAS))}，实际 {schema!r}",
            subject=relative,
        )
    raw_files = data.get("files") or []
    entries: list[ManifestEntry] = []
    notices: list[Notice] = []
    seen: set[str] = set()
    for index, item in enumerate(raw_files):
        if not isinstance(item, Mapping):
            raise StructureError(
                "invalid_tree", "invalid_files_manifest", f"files[{index}] 必须是对象", subject=relative
            )
        try:
            entry = ManifestEntry(
                file_id=str(item["file_id"]),
                path=str(item["path"]),
                media_type=str(item.get("media_type") or DEFAULT_FILE_MEDIA_TYPE),
                sha256=str(item["sha256"]),
                size=int(item["size"]),
                storage=str(item.get("storage") or STORAGE_TEXT),
                ref=_parse_manifest_ref(item.get("ref"), relative, index),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise StructureError(
                "invalid_tree", "invalid_files_manifest", f"files[{index}] 字段不全：{exc}", subject=relative
            ) from exc
        if not is_valid_sha256(entry.sha256):
            # fail-closed：sha256 是对象地址/内容身份，形态非法一律拒（v1/v2 同口径）。
            # 否则 `storage=objects` 会把畸形摘要当对象路径拼，读路径直接抛路径防护错误，
            # 让整个 Space 从「可报告 broken」退化成「不可读」。
            raise StructureError(
                "invalid_tree",
                "invalid_files_manifest",
                f"files[{index}] 的 sha256 必须是裸 64 位小写十六进制：{entry.sha256!r}",
                subject=relative,
            )
        if entry.storage not in STORAGE_KINDS:
            raise StructureError(
                "invalid_tree",
                "invalid_files_manifest",
                f"files[{index}] 的 storage 必须是 {' / '.join(sorted(STORAGE_KINDS))}，实际 {entry.storage!r}",
                subject=relative,
            )
        if schema == FILES_SCHEMA_V1 and (entry.storage != STORAGE_TEXT or entry.ref is not None):
            # fail-closed：v1 清单不许夹带 v2 字段——否则「版本号说 v1、实际用了 objects」
            # 会让只认 v1 的读者把对象字节当文本域静默处理。
            raise StructureError(
                "invalid_tree",
                "invalid_files_manifest",
                f"files[{index}] 使用了 v2 字段（storage={entry.storage!r} / ref），"
                f"但 manifest schema 是 {FILES_SCHEMA_V1}；请显式写 {FILES_SCHEMA_V2}",
                subject=relative,
            )
        # path 是相对 __files__/ 的路径，不允许逃逸所属 Page（契约 §6）
        try:
            fsops.logical_parts(entry.path)
        except fsops.PathGuardError as exc:
            raise StructureError(
                "invalid_tree",
                "file_path_escape",
                f"manifest 的 path 非法（必须相对 __files__/ 且不逃逸）：{entry.path!r}（{exc.code}）",
                subject=relative,
            ) from exc
        if ".." in entry.path.replace("\\", "/").split("/"):
            raise StructureError(
                "invalid_tree", "file_path_escape", f"manifest 的 path 含 '..'：{entry.path!r}", subject=relative
            )
        if entry.file_id in seen:
            raise StructureError(
                "invalid_tree",
                "duplicate_file_id",
                f"manifest 的 file_id 重复：{entry.file_id}",
                subject=relative,
            )
        seen.add(entry.file_id)
        entries.append(entry)
    return tuple(entries), tuple(notices)


def read_relations(root: str) -> tuple[tuple[RelationRecord, ...], tuple[Notice, ...]]:
    relative = f"{SPACE_DIR}/{RELATIONS_NAME}"
    if not _exists(root, relative):
        return (), ()
    data = parse_json(read_bytes_required(root, relative), subject=relative)
    if not isinstance(data, Mapping) or data.get("schema") != RELATIONS_SCHEMA:
        raise StructureError(
            "invalid_tree",
            "unsupported_schema",
            f"relations.json 的 schema 必须是 {RELATIONS_SCHEMA}",
            subject=relative,
        )
    records: list[RelationRecord] = []
    for index, item in enumerate(data.get("relations") or []):
        if not isinstance(item, Mapping):
            raise StructureError(
                "invalid_tree", "invalid_relations", f"relations[{index}] 必须是对象", subject=relative
            )
        try:
            records.append(
                RelationRecord(
                    relation_id=str(item["relation_id"]),
                    source=str(item["source"]),
                    target=str(item["target"]),
                    type=str(item["type"]),
                    anchor=(str(item["anchor"]) if item.get("anchor") is not None else None),
                )
            )
        except KeyError as exc:
            raise StructureError(
                "invalid_tree", "invalid_relations", f"relations[{index}] 缺字段：{exc}", subject=relative
            ) from exc
    return tuple(records), ()


def read_aliases(root: str) -> tuple[tuple[AliasRecord, ...], tuple[Notice, ...]]:
    relative = f"{SPACE_DIR}/{ALIASES_NAME}"
    if not _exists(root, relative):
        return (), ()
    data = parse_json(read_bytes_required(root, relative), subject=relative)
    if not isinstance(data, Mapping) or data.get("schema") != ALIASES_SCHEMA:
        raise StructureError(
            "invalid_tree",
            "unsupported_schema",
            f"aliases.json 的 schema 必须是 {ALIASES_SCHEMA}",
            subject=relative,
        )
    records: list[AliasRecord] = []
    for index, item in enumerate(data.get("aliases") or []):
        if not isinstance(item, Mapping):
            raise StructureError(
                "invalid_tree", "invalid_aliases", f"aliases[{index}] 必须是对象", subject=relative
            )
        try:
            records.append(
                AliasRecord(
                    scope=str(item["scope"]), alias=str(item["alias"]), target=str(item["target"])
                )
            )
        except KeyError as exc:
            raise StructureError(
                "invalid_tree", "invalid_aliases", f"aliases[{index}] 缺字段：{exc}", subject=relative
            ) from exc
    return tuple(records), ()


# ---------------------------------------------------------------------------
# 引用（契约 §8）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LinkResolution:
    """一条链接的解析结论。`canonical` 为 None 表示未解析（原文保留）。"""

    kind: str  # page | file | external | logical | unresolved
    canonical: str | None
    value: str
    detail: str = ""


def canonical_page_reference(page_id: str, anchor: str | None = None) -> str:
    base = f"{CANONICAL_SCHEME}page/{page_id}"
    return f"{base}#{anchor}" if anchor else base


def canonical_file_reference(file_id: str) -> str:
    return f"{CANONICAL_SCHEME}file/{file_id}"


def canonical_block_reference(page_id: str, block_id: str) -> str:
    return canonical_page_reference(page_id, block_id)


_CANONICAL_RE = re.compile(r"^wiki://(page|file)/([^#\s]+)(?:#([^\s]+))?$")


def parse_canonical(value: str) -> tuple[str, str, str | None] | None:
    """解析 `wiki://page/<id>#<anchor>` / `wiki://file/<id>`；非规范形式返回 None。"""

    match = _CANONICAL_RE.match(value or "")
    if not match:
        return None
    return match.group(1), match.group(2), match.group(3)


def to_core_reference(canonical: str) -> str:
    """规范交换形式 → core 的 `page:`/`file:`/`block:` 形式。"""

    parsed = parse_canonical(canonical)
    if parsed is None:
        raise ValueError(f"不是规范交换形式：{canonical!r}")
    kind, object_id, anchor = parsed
    if kind == "file":
        if anchor:
            raise ValueError(f"File 引用不接受锚点：{canonical!r}")
        return f"file:{object_id}"
    if anchor:
        return f"block:{object_id}:{anchor}"
    return f"page:{object_id}"


def from_core_reference(reference: str) -> str:
    """core 的 `page:`/`file:`/`block:` → 规范交换形式（外部地址原样返回）。"""

    if reference.startswith("page:"):
        return canonical_page_reference(reference[len("page:") :])
    if reference.startswith("file:"):
        return canonical_file_reference(reference[len("file:") :])
    if reference.startswith("block:"):
        body = reference[len("block:") :]
        page_id, _, block_id = body.partition(":")
        return canonical_block_reference(page_id, block_id)
    return reference


def _indexes(root: str) -> tuple[dict[str, str], dict[tuple[str, str], str]]:
    """即时扫描出的 物理路径 → 逻辑 ID 索引（仅当调用方没提供时使用）。"""

    scan = scan_page_dirs(root)
    page_index = {item.relative: page_id_of(root, item.relative) for item in scan.page_dirs}
    file_index: dict[tuple[str, str], str] = {}
    for item in scan.page_dirs:
        entries, _ = read_manifest(root, item.relative)
        for entry in entries:
            file_index[(item.relative, entry.path.replace("\\", "/"))] = entry.file_id
    return page_index, file_index


def page_id_of(root: str, relative: str) -> str:
    """读一个页面目录的 page_id（索引构建用；失败时返回空串）。"""

    try:
        return read_page_meta(root, relative).page_id
    except StructureError:
        return ""


def resolve_link(
    target: str,
    *,
    from_page: str,
    page_index: Mapping[str, str] | None = None,
    file_index: Mapping[tuple[str, str], str] | None = None,
    root: str | None = None,
) -> LinkResolution:
    """把一条链接目标解析成逻辑地址（契约 §8）。

    - 外部地址（http/https/mailto）原样保留。
    - 已经是逻辑形式（`page:`/`file:`/`block:`/`wiki://`）→ 规范化。
    - 本地相对路径 → 相对**所属页面目录**解析：目录 / `__index__.md` / `__content__.json` → Page；
      `<pagedir>/__files__/<name>` → File；解析不到 → `unresolved`（原文保留并报告）。
    """

    value = (target or "").strip()
    if not value:
        return LinkResolution("unresolved", None, value, "空链接目标")
    lowered = value.lower()
    for prefix in ("http://", "https://", "mailto:", "//"):
        if lowered.startswith(prefix):
            return LinkResolution("external", value, value)
    if value.startswith(CANONICAL_SCHEME):
        parsed = parse_canonical(value)
        if parsed is None:
            return LinkResolution("unresolved", None, value, "wiki:// 形式非法")
        return LinkResolution("logical", value, value)
    if value.startswith(("page:", "file:", "block:")):
        return LinkResolution("logical", from_core_reference(value), value)

    path_part, _, anchor = value.partition("#")
    path_part = path_part.split("?")[0]

    if page_index is None or file_index is None:
        if root is None:
            return LinkResolution("unresolved", None, value, "缺物理索引，无法解析本地相对链接")
        auto_pages, auto_files = _indexes(root)
        page_index = page_index if page_index is not None else auto_pages
        file_index = file_index if file_index is not None else auto_files

    if not path_part:
        page_id = page_index.get(from_page, "")
        if not page_id:
            return LinkResolution("unresolved", None, value, "纯锚点但来源页不在索引中")
        return LinkResolution("logical", canonical_page_reference(page_id, anchor), value)

    joined = posixpath.normpath(posixpath.join(from_page, path_part.replace("\\", "/")))
    segments = [part for part in joined.split("/") if part not in ("", ".")]
    if not segments or segments[0] == ".." or joined.startswith(".."):
        return LinkResolution("unresolved", None, value, "相对链接逃出 Space 根")

    normalized = "/".join(segments)
    candidate_dirs = [normalized]
    base = posixpath.basename(normalized)
    if base in (PLAIN_BODY_NAME, RICH_BODY_NAME):
        candidate_dirs.insert(0, posixpath.dirname(normalized))
    for candidate in candidate_dirs:
        page_id = page_index.get(candidate)
        if page_id:
            return LinkResolution("page", canonical_page_reference(page_id, anchor or None), value)
    # File：<page>/__files__/<path>
    if f"/{FILES_DIR}/" in "/" + normalized:
        head, _, tail = ("/" + normalized).partition(f"/{FILES_DIR}/")
        page_rel = head.lstrip("/")
        file_id = file_index.get((page_rel, tail))
        if file_id:
            return LinkResolution("file", canonical_file_reference(file_id), value)
        for (index_page, index_path), index_id in file_index.items():
            if index_page == page_rel and (index_path == tail or index_path.endswith("/" + tail)):
                return LinkResolution("file", canonical_file_reference(index_id), value)
    return LinkResolution("unresolved", None, value, "目标不在物理树中")


# ---------------------------------------------------------------------------
# 扫描
# ---------------------------------------------------------------------------


def scan_page_dirs(root: str) -> ScanResult:
    """自顶向下扫页面目录；不进 `__files__/`、`__cache__/`、`__temp__/`、`.wiki/`，不展开重解析点。"""

    result = ScanResult()
    base = fsops.strip_long_prefix(root)

    def walk(current: str, relative: str, parent_relative: str | None) -> None:
        result.page_dirs.append(
            PageDir(
                relative=relative,
                path=current,
                parent_relative=parent_relative,
                name=posixpath.basename(relative) if relative else "",
            )
        )
        try:
            entries = fsops.iter_children(current)
        except fsops.PathGuardError as exc:
            result.notices.append(
                notice(
                    "page_dir_unreadable",
                    f"目录不可读（{exc.code}），扫描不展开：{relative or '<root>'}",
                    relative or "<root>",
                )
            )
            result.skipped.append(relative)
            return
        names = [entry.name for entry in entries]
        for group in fsops.case_collisions(names):
            result.notices.append(
                notice(
                    "slug_collision",
                    f"同一目录下仅大小写不同的名字：{list(group)}（Windows 上不可能并存，说明数据来源与卷语义不一致）",
                    relative or "<root>",
                )
            )
        for group in fsops.normal_form_conflicts(names):
            result.notices.append(
                notice(
                    "unicode_normalization_conflict",
                    f"同一目录下 NFC 归一后相同的名字：{list(group)}（跨平台预留告警）",
                    relative or "<root>",
                )
            )
        for entry in entries:
            child_relative = fsops.join_relative(relative, entry.name)
            if entry.name.startswith("."):
                continue  # .wiki / .stage-* / .DS_Store 等控制与临时条目
            if (
                entry.name.startswith(NON_PAGE_DIR_PREFIX)
                and entry.name.endswith(NON_PAGE_DIR_SUFFIX)
            ):
                continue  # __files__/ __cache__/ __temp__/ __src__/ … 是固有结构，绝不当作 Page
            if entry.is_dir(follow_symlinks=False):
                tag = fsops.reparse_tag(entry.path)
                if tag:
                    result.skipped.append(child_relative)
                    result.notices.append(
                        notice(
                            "page_dir_unscanned",
                            f"目录是重解析点（{fsops.describe_reparse(tag)}），扫描不展开：{child_relative}",
                            child_relative,
                        )
                    )
                    continue
                if not fsops.SLUG_RE.match(entry.name):
                    result.notices.append(
                        notice(
                            "slug_not_conforming",
                            f"目录名不是契约 §4.1 的 slug 形态（不是错误，但跨平台可能出问题）：{child_relative}",
                            child_relative,
                        )
                    )
                walk(entry.path, child_relative, relative)
                continue
            if entry.name not in KNOWN_PAGE_ENTRIES:
                result.notices.append(
                    notice(
                        "page_dir_unexpected_entry",
                        f"页面目录里有未登记的条目（不参与结构，也不删除）：{child_relative}",
                        child_relative,
                    )
                )

    walk(base, "", None)
    return result


# ---------------------------------------------------------------------------
# 渲染（模型 → 逻辑路径 → 字节）
# ---------------------------------------------------------------------------


def assign_page_paths(
    model: SpaceModel, existing: Mapping[str, str] | None = None
) -> dict[str, str]:
    """给每个 Page 分配物理目录（相对 Space 根；根页是空串）。

    `existing`（通常是上一次 load 的 `page_paths`）里的**目录名**优先保留：不静默改名——
    手工改过的目录名只有显式改名操作才会变；父位置会跟随模型（MovePage 就是整棵目录搬家）。
    缺条目的页按 `slugify(title)` / `page-<hash>` 生成，同级重名追加 `-2`。
    """

    known = dict(existing or {})
    root_id = model.root_page_id
    if root_id not in model.pages:
        raise StructureError(
            "invalid_tree", "root_missing", f"root_page_id 不在 pages 中：{root_id}", subject=root_id
        )
    assigned: dict[str, str] = {}

    def choose_name(page_id: str, used: list[str]) -> str:
        record = model.pages[page_id]
        known_rel = known.get(page_id)
        if known_rel:
            _assert_safe_relative(known_rel, page_id)
            candidate = posixpath.basename(known_rel)
        else:
            candidate = fsops.slugify_title(record.title) or fsops.fallback_slug(page_id)
        try:
            fsops.check_entry_name(candidate)
        except fsops.PathGuardError:
            candidate = fsops.fallback_slug(page_id)
        occupied = {item.casefold() for item in used}
        if candidate.casefold() in occupied:
            stem, dot, ext = candidate.rpartition(".")
            if not dot:
                stem, ext = candidate, ""
            index = 2
            while True:
                proposal = f"{stem}-{index}" + (f".{ext}" if ext else "")
                if proposal.casefold() not in occupied:
                    candidate = proposal
                    break
                index += 1
        used.append(candidate)
        return candidate

    def place(page_id: str, relative: str) -> None:
        assigned[page_id] = relative
        used: list[str] = []
        for child in children(model, page_id):
            name = choose_name(child.page_id, used)
            place(child.page_id, fsops.join_relative(relative, name))

    place(root_id, "")
    for page_id in model.pages:
        if page_id not in assigned:  # 不可达页也要有落点，否则 save 会静默丢页
            base = fsops.slugify_title(model.pages[page_id].title) or fsops.fallback_slug(page_id)
            assigned[page_id] = fsops.join_relative("orphans", base)
    return assigned


def _assert_safe_relative(relative: str, page_id: str) -> None:
    if not relative:
        raise StructureError(
            "invalid_tree", "invalid_page_path", f"非根页不能落在 Space 根：{page_id}", subject=page_id
        )
    try:
        fsops.logical_parts(relative)
    except fsops.PathGuardError as exc:
        raise StructureError(
            "invalid_tree", "invalid_page_path", f"页面路径不安全：{relative!r}（{exc.code}）", subject=page_id
        ) from exc


def safe_file_name(filename: str, taken: Iterable[str]) -> str:
    """把显示名转成物理文件名（保留扩展名；冲突追加 `-2`）。"""

    raw = (filename or "file").replace("\\", "/").split("/")[-1].strip() or "file"
    stem, dot, suffix = raw.rpartition(".")
    if not dot:
        stem, suffix = raw, ""
    try:
        fsops.check_entry_name(raw)
        candidate = raw
    except fsops.PathGuardError:
        cleaned = "".join(
            char if (char.isascii() and (char.isalnum() or char in "-_.")) else "-" for char in raw
        ).strip("-.")
        candidate = cleaned or "file"
        if "." not in candidate and suffix:
            candidate = f"{candidate}.{suffix}"
        try:
            fsops.check_entry_name(candidate)
        except fsops.PathGuardError:
            candidate = "file"
    occupied = {item.casefold() for item in taken}
    if candidate.casefold() not in occupied:
        return candidate
    index = 2
    base_stem = candidate.rpartition(".")[0] if "." in candidate else candidate
    ext = candidate[len(base_stem) + 1 :] if "." in candidate else ""
    while True:
        proposal = f"{base_stem}-{index}" + (f".{ext}" if ext else "")
        if proposal.casefold() not in occupied:
            return proposal
        index += 1


def render_space(
    model: SpaceModel,
    *,
    page_paths: Mapping[str, str] | None = None,
    space_meta: SpaceMeta | None = None,
    file_bytes: Mapping[str, bytes] | None = None,
    payload_filter: Callable[[str, str], bool] | None = None,
) -> tuple[dict[str, bytes], tuple[Notice, ...]]:
    """模型 → 「逻辑相对路径 → 字节」。不落地（落地是 backend 的暂存/发布）。

        `file_bytes` 为 FileId → 原始字节；缺失的 File 会渲染 manifest 条目但**不写字节**
        （调用方须先补齐，或由 backend 从既有物理位置回读）。

        `payload_filter(file_id, relative)`：返回 `False` 即「这批字节不嵌进 outputs」。
        backend 用它做增量写的第一遍——先只渲染文本/清单产物并**问出每个 File 的目标落点**，
        再只给「需要重写」的 File 补字节。默认 `None` = 全量嵌入（既有行为）。

        M2：`storage=objects` 的条目**只写进 Page 对象区**，这里不生成 `__files__/<path>`
        物化副本；`ref` 条目同理（字节不属于本 Page）。
        
    """

    paths_map = assign_page_paths(model, page_paths)
    outputs: dict[str, bytes] = {}
    notices: list[Notice] = []

    meta = space_meta or SpaceMeta(model.space_id, model.root_page_id)
    outputs[space_meta_rel()] = dump_json(meta.to_dict())

    for page_id in sorted(model.pages, key=lambda item: (paths_map[item], item)):
        record = model.pages[page_id]
        relative = paths_map[page_id]
        outputs[page_meta_rel(relative)] = dump_json(PageMeta(
            page_id=record.page_id,
            title=record.title,
            order=record.order,
            content_profile=record.content_profile,
            aliases=record.aliases,
            generated=bool(getattr(record, "generated", False)),
        ).to_dict())
        if record.content_profile == PROFILE_RICH and isinstance(record.content, ast.Document):
            outputs[rich_body_rel(relative)] = dump_json(ast.document_to_dict(record.content))
            projection = ast.to_markdown(record.content)
            for degradation in projection.degradations:
                notices.append(
                    notice(
                        "projection_degraded",
                        f"{page_id} 的 Markdown 投影有损（{degradation.kind}）：{degradation.detail}",
                        page_id,
                    )
                )
            outputs[plain_body_rel(relative)] = _ensure_trailing_newline(
                projection.text
            ).encode("utf-8")
        else:
            text = record.content if isinstance(record.content, str) else ""
            outputs[plain_body_rel(relative)] = text.encode("utf-8")

        owned = [item for item in record.file_ids if item in model.files]
        if not owned:
            continue
        entries: list[ManifestEntry] = []
        taken: list[str] = []
        for file_id in owned:
            file_record = model.files[file_id]
            relative_file = _file_relative_name(file_record, taken)
            taken.append(relative_file)
            ref = getattr(file_record, "ref", None)
            entries.append(
                ManifestEntry(
                    file_id=file_record.file_id,
                    path=relative_file,
                    media_type=file_record.media_type,
                    sha256=file_record.sha256,
                    size=file_record.size,
                    storage=getattr(file_record, "storage", STORAGE_TEXT),
                    # 上游引用原样写回（M1-D）：字节不属于本 Page，本 Page 不写字节
                    ref=ref,
                )
            )
            if ref is not None:
                continue
            if getattr(file_record, "storage", STORAGE_TEXT) == STORAGE_OBJECTS:
                # M2：objects 条目只存在于 Page 对象区，**不再写** __files__/<path> 物化副本
                continue
            payload = (file_bytes or {}).get(file_id)
            target = fsops.join_relative(files_dir_rel(relative), relative_file)
            embed = True if payload_filter is None else payload_filter(file_id, target)
            if payload is not None and embed:
                outputs[target] = payload
        outputs[manifest_rel(relative)] = dump_json(
            {
                # 只有真正用到 v2 字段（objects/ref）的页才升 schema；文本-only 页保持 v1 字节。
                "schema": (
                    FILES_SCHEMA_V2
                    if any(item.storage != STORAGE_TEXT or item.ref is not None for item in entries)
                    else FILES_SCHEMA_V1
                ),
                "files": [item.to_dict() for item in entries],
            }
        )

    if model.relations:
        outputs[f"{SPACE_DIR}/{RELATIONS_NAME}"] = dump_json(
            {
                "schema": RELATIONS_SCHEMA,
                "relations": [record.to_dict() for record in model.relations],
            }
        )
    if model.aliases:
        outputs[f"{SPACE_DIR}/{ALIASES_NAME}"] = dump_json(
            {
                "schema": ALIASES_SCHEMA,
                "aliases": [record.to_dict() for record in model.aliases],
            }
        )
    return outputs, tuple(notices)


def _file_relative_name(record: FileRecord, taken: Sequence[str]) -> str:
    """File 的物理相对名（相对 `__files__/`）：优先沿用上次落地的 locations，否则从显示名派生。

    **安全边界（D1）**：`locations.path` 是外部可编辑数据，`__files__/..../../../x` 这种
    带 `..` 的尾巴必须整条拒，绝不能拼进暂存/发布路径——`__files__/` 内的多级正常路径
    （`sub/report.md`）照常放行。

    M2：`record.path`（load 时来自 manifest）优先——对象条目**没有物化视图**，
    不能再用 locations（对象路径）反推 manifest 名。
    """

    explicit = getattr(record, "path", None)
    if isinstance(explicit, str) and explicit:
        normalized = explicit.replace("\\", "/")
        try:
            fsops.logical_parts(normalized)
        except fsops.PathGuardError as exc:
            raise StructureError(
                "invalid_tree",
                "file_path_escape",
                f"File {record.file_id} 的 path 非法（{exc.code}）：{explicit!r}"
                "（必须相对 __files__/ 且不含 '..'，不得逃逸所属 Page）",
                subject=record.file_id,
            ) from exc
        return normalized

    for location in record.locations:
        raw = str(location.get("path") or "")
        if not raw:
            continue
        parts = raw.replace("\\", "/").split("/")
        if FILES_DIR not in parts:
            continue
        tail = "/".join(parts[parts.index(FILES_DIR) + 1 :])
        if not tail:
            continue
        try:
            fsops.logical_parts(tail)
        except fsops.PathGuardError as exc:
            raise StructureError(
                "invalid_tree",
                "file_path_escape",
                f"File {record.file_id} 的 locations.path 非法（{exc.code}）：{raw!r}"
                "（必须相对 __files__/ 且不含 '..'，不得逃逸所属 Page）",
                subject=record.file_id,
            ) from exc
        return tail
    return safe_file_name(record.filename, taken)


def _ensure_trailing_newline(text: str) -> str:
    return text if text.endswith("\n") or not text else text + "\n"


def space_relative_file_path(page_rel: str, name: str) -> str:
    return fsops.join_relative(files_dir_rel(page_rel), name)


def _exists(root: str, relative: str) -> bool:
    try:
        fsops.resolve_inside(root, relative)
    except fsops.PathGuardError as exc:
        if exc.code == fsops.E_PATH_MISSING:
            return False
        # 其他拒绝（末段是链接、名字非法…）都不能当「不存在」：往上抛，让 backend 报结构错误
        raise StructureError(
            "invalid_tree", "path_not_usable", f"路径不可用（{exc.code}）：{relative}", subject=relative
        ) from exc
    return True
