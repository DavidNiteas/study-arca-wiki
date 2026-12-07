"""`wiki-file/v1` FileRecord（契约 Page与File §3）。

校验口径（契约字段表 + 不变量）：

- `file_id` / 必填、命名空间 `file_`；`owner_page_id` 必须指向 Page 命名空间。
- `sha256`：原始字节 SHA-256，**裸 64 位小写十六进制**。
- `size`：非负整数（bool 不算）。
- `filename`：显示文件名（非 ID），非空、不含路径分隔符。
- `media_type`：标准 MIME；未知一律 `application/octet-stream`（不猜）。
- `locations`：物理位置数组，可为空**但须说明不可用原因**——空数组时必须给
  `locations_note`（辅助字段，见偏离记录 D4）。
- `revision`：不透明修订值（Backend 生成）。

`source_page_id`/`source_revision` 是 `project_page`（契约 §6）要求的生成元数据，
FileRecord 原字段表未列，作为辅助字段登记（偏离记录 D5）。

"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, ClassVar, Mapping

from ..errors import InvalidId, Violation
from ..identity.ids import validate_id

FILE_SCHEMA = "wiki-file/v1"

#: 未声明类型的默认 MIME（契约 §3）
DEFAULT_MEDIA_TYPE = "application/octet-stream"

#: File 字节的存放域（version-chain M1）：`text` = 页面 __files__/<path>；
#: `objects` = Page 自持对象区 `__files__/objects/ab/cd/<sha256>`（物化视图仍可存在）。
STORAGE_TEXT = "text"
STORAGE_OBJECTS = "objects"
STORAGE_KINDS = frozenset({STORAGE_TEXT, STORAGE_OBJECTS})

#: 裸 64 位小写十六进制（`\Z` 而非 `$`：`$` 会放行「64 hex + 尾随换行」）
SHA256_RE = re.compile(r"^[0-9a-f]{64}\Z")

#: 标准 MIME 形状（type/subtype）
MEDIA_TYPE_RE = re.compile(r"^[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+$")

#: 上游引用坐标的字段表（fork 得来的字节不属于本 Page；version-chain M1-D）
REF_KEYS: tuple[str, ...] = ("project", "page", "sha256", "commit")

_FORBIDDEN_FILENAME_CHARS = ("/", "\\", "\0")


@dataclass(frozen=True)
class FileRecord:
    """一条 File 记录。不拥有子 Page、不参与 Page 树。

    `ref` 覆盖 `storage`：ref 条目只登记上游坐标，字节不属于本 Page；此时 `storage`
    仅为**布局占位**（无消费方——读/写都会先看 ref 并跳过本地字节）。M3 的
    `--deepcopy` 把上游字节纳入本 Page 时才写 `storage=objects`。

    `path` 是 manifest 逻辑名（相对 `__files__/`）。`storage=objects` 条目**没有物化视图**，
    靠它保住 manifest `path` 的读写往返；`None` 时由 locations/显示名派生。
    """

    file_id: str
    owner_page_id: str
    filename: str
    media_type: str
    size: int
    sha256: str
    locations: tuple[Mapping[str, Any], ...] = ()
    revision: str = ""
    locations_note: str | None = None
    source_page_id: str | None = None
    source_revision: str | None = None
    projected: bool = False
    #: 字节存放域（version-chain M1）：`text` 是 v1 语义；`objects` 表示权威字节在
    #: Page 自持对象区（manifest v2 的 `storage` 字段即由此写出）。缺省不写进 to_dict。
    storage: str = STORAGE_TEXT
    #: 上游引用坐标（version-chain M1-D）：非 None 表示 fork 得来的节点，字节**不属于**
    #: 本 Page，只登记 `{project,page,sha256,commit}`；回存时原样写回 manifest。
    ref: Mapping[str, str] | None = None
    #: manifest 里的逻辑相对名（相对 `__files__/`）。None = 由 `locations`/显示名派生。
    #: 对象条目不再有物化视图，靠它保住 manifest `path` 的往返保真。
    path: str | None = None

    schema: ClassVar[str] = FILE_SCHEMA

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "schema": FILE_SCHEMA,
            "file_id": self.file_id,
            "owner_page_id": self.owner_page_id,
            "filename": self.filename,
            "media_type": self.media_type,
            "size": self.size,
            "sha256": self.sha256,
            "locations": [dict(item) for item in self.locations],
            "revision": self.revision,
        }
        if self.locations_note is not None:
            data["locations_note"] = self.locations_note
        if self.source_page_id is not None:
            data["source_page_id"] = self.source_page_id
        if self.source_revision is not None:
            data["source_revision"] = self.source_revision
        if self.projected:
            data["projected"] = True
        if self.storage != STORAGE_TEXT:
            data["storage"] = self.storage
        if self.ref is not None:
            data["ref"] = dict(self.ref)
        if self.path is not None:
            data["path"] = self.path
        return data


def _violation(code: str, message: str, object_id: str) -> Violation:
    return Violation(code=code, message=message, object_id=object_id)


def is_valid_sha256(value: object) -> bool:
    return isinstance(value, str) and bool(SHA256_RE.match(value))


def validate_file(record: FileRecord) -> list[Violation]:
    """单条 File 记录校验；返回全部诊断（不抛异常）。"""

    found: list[Violation] = []
    object_id = getattr(record, "file_id", "") or ""

    try:
        validate_id(record.file_id, "file")
    except InvalidId as exc:
        found.append(_violation("invalid_file_id", str(exc), object_id))

    try:
        validate_id(record.owner_page_id, "page")
    except InvalidId as exc:
        found.append(_violation("invalid_owner_page_id", str(exc), object_id))

    filename = record.filename
    if not isinstance(filename, str) or not filename:
        found.append(_violation("empty_filename", "filename 不能为空", object_id))
    elif filename in {".", ".."} or any(char in filename for char in _FORBIDDEN_FILENAME_CHARS):
        found.append(
            _violation(
                "invalid_filename",
                f"filename 是显示名而非路径，不得含分隔符/保留名：{filename!r}",
                object_id,
            )
        )

    if not isinstance(record.media_type, str) or not MEDIA_TYPE_RE.match(record.media_type or ""):
        found.append(
            _violation(
                "invalid_media_type",
                f"media_type 必须是标准 MIME（未知用 {DEFAULT_MEDIA_TYPE}）：{record.media_type!r}",
                object_id,
            )
        )

    if not isinstance(record.size, int) or isinstance(record.size, bool) or record.size < 0:
        found.append(_violation("invalid_size", f"size 必须是非负整数：{record.size!r}", object_id))

    if not is_valid_sha256(record.sha256):
        found.append(
            _violation(
                "invalid_sha256",
                f"sha256 必须是裸 64 位小写十六进制：{record.sha256!r}",
                object_id,
            )
        )

    if not isinstance(record.locations, (tuple, list)):
        found.append(_violation("invalid_locations", "locations 必须是物理位置数组", object_id))
    else:
        for item in record.locations:
            if not isinstance(item, Mapping):
                found.append(
                    _violation("invalid_locations", f"location 必须是映射：{item!r}", object_id)
                )
                continue
            if any(not isinstance(key, str) for key in item):
                found.append(
                    _violation("invalid_locations", "location 的键必须是字符串", object_id)
                )
        if not record.locations and not record.locations_note:
            found.append(
                _violation(
                    "unexplained_locations",
                    "locations 为空时必须说明不可用原因（locations_note）",
                    object_id,
                )
            )

    if not isinstance(record.revision, str) or not record.revision:
        found.append(
            _violation("empty_revision", "revision 由 Backend 生成且不可省略（不透明修订值）", object_id)
        )

    if record.source_page_id is not None:
        try:
            validate_id(record.source_page_id, "page")
        except InvalidId as exc:
            found.append(_violation("invalid_source_page_id", str(exc), object_id))

    if not isinstance(record.projected, bool):
        found.append(
            _violation(
                "invalid_projected_flag",
                f"projected 必须是 bool（投影产物标记）：{record.projected!r}",
                object_id,
            )
        )

    if not isinstance(record.storage, str) or record.storage not in STORAGE_KINDS:
        found.append(
            _violation(
                "invalid_storage",
                f"storage 必须是 {' / '.join(sorted(STORAGE_KINDS))}：{record.storage!r}",
                object_id,
            )
        )

    if record.ref is not None:
        if not isinstance(record.ref, Mapping):
            found.append(
                _violation(
                    "invalid_ref",
                    f"ref 必须是映射或 None：{type(record.ref).__name__}",
                    object_id,
                )
            )
        else:
            missing = [key for key in REF_KEYS if key not in record.ref]
            extra = sorted(set(record.ref) - set(REF_KEYS))
            if missing or extra:
                found.append(
                    _violation(
                        "invalid_ref",
                        f"ref 字段集不符（缺 {missing}，多 {extra}）：必须是 {list(REF_KEYS)}",
                        object_id,
                    )
                )
            else:
                bad = [
                    key
                    for key in REF_KEYS
                    if not isinstance(record.ref[key], str) or not record.ref[key]
                ]
                if bad:
                    found.append(
                        _violation("invalid_ref", f"ref.{bad} 必须是非空字符串", object_id)
                    )

    if record.path is not None:
        if not _is_valid_manifest_path(record.path):
            found.append(
                _violation(
                    "invalid_path",
                    f"path 必须是相对 __files__/ 的路径（不含 '..'/绝对路径/盘符）：{record.path!r}",
                    object_id,
                )
            )

    return found


def _is_valid_manifest_path(value: object) -> bool:
    """manifest 逻辑相对路径：非空、相对、无 `..`/空段/绝对路径/盘符。"""

    if not isinstance(value, str) or not value:
        return False
    normalized = value.replace("\\", "/")
    if normalized.startswith("/") or (len(normalized) >= 2 and normalized[1] == ":"):
        return False
    parts = normalized.split("/")
    return all(part not in ("", ".", "..") for part in parts)
