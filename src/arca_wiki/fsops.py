"""文件系统内核：四段式路径防护 + 受管写原语（`tech-deep-dive.md` §3.3 实测版的落地）。

**位置说明**：本模块原为 `arca_wiki/adapters/filesystem/paths.py`，现提升为 **core 之上、
adapters 之下的共享内核**：路径防护与受管写原语（暂存/发布/身份复核）都从这里取，
适配器不各自重写一套。
依赖方向：`core`（零 I/O）← `fsops`（宿主原语 + 防护）← `adapters`。
登记见库内偏离登记。

为什么不是一句 `is_relative_to(root.resolve())`：实测（本机 Win11，`LongPathsEnabled=0`）
显示那条老写法覆盖 junction/symlink/`..`/绝对路径/UNC，但**漏硬链接、漏 TOCTOU、
误杀长路径、放行 `nul`/尾点/尾空格**。本模块把防护拆成四段，每段单独可测：

1. **逻辑路径语法校验**（`logical_parts`）：相对路径、无 `..`、无非法字符、无尾点尾空格、
  无保留设备名、段长 ≤ 80 字节。
2. **逐组件物理审计**（`resolve_inside`）：每个中间组件 `lstat` 后检查重解析点
  （junction/symlink，用 `st_reparse_tag` 而不是 `os.path.islink`——实测 junction 的
  `islink` 是 `False`）；外部链接拒绝，内部链接告警，末段是链接一律拒绝。
3. **身份复核**（`read_guarded` / `write_guarded`）：打开前后比对 `(st_ino, st_dev)`，
  读写都从**已复核的句柄**走；硬链接在写路径上拒绝、读路径上只告警。
4. **发布纪律**（`stage_bytes` + `publish_staged`）：暂存文件必须与目标**同卷**
  （跨卷 `os.replace` 实测 `errno=18 / winerror=17`），Windows 不 `fsync` 目录
  （打不开目录句柄，实测 `PermissionError`）。

TOCTOU 的**残余窗口**（如实写在这里，不假装没有）：

- `resolve_inside` 的逐组件审计与随后的 `open()` 之间仍有窗口：攻击者可以在这一刻把
 某段换成指向根外的链接。`read_guarded` 用 `fstat(fd)` 复核 `(st_ino, st_dev)` 挡住
 「换了另一个文件」的情形，因此**读到的字节一定来自被复核的 inode**；但无法阻止
 攻击者对同一个 inode 在读取过程中写入（这需要卷级快照或共享锁，本层不声明）。
- 写路径的残余窗口更小：所有写入都走「同目录暂存 → `os.replace`」，`os.replace` 不跟随
 目标位置的重解析点（实测 junction 目标 `PermissionError`），所以「替换到链接后面」不成立；
 但暂存文件本身被替换成硬链接的情形仍只能靠 `st_nlink` 检查发现。

命名对齐：任务书写作 `_inside(path, root)`，本模块主实现叫 `resolve_inside(root, value)`
（与 tech-deep-dive 的实测代码同参序），`_inside` 是等价的薄包装（参数序为 `(path, root)`）。

"""

from __future__ import annotations

import errno
import hashlib
import os
import re
import secrets
import stat as stat_module
import unicodedata
from dataclasses import dataclass
from typing import BinaryIO, Iterable, Sequence

# ---------------------------------------------------------------------------
# 错误码（映射为 forge 错误码）
# ---------------------------------------------------------------------------

E_PATH_INVALID = "E_PATH_INVALID"
E_PATH_ESCAPE = "E_PATH_ESCAPE"
E_PATH_MISSING = "E_PATH_MISSING"
E_PATH_CHANGED = "E_PATH_CHANGED"
E_HARDLINK_TARGET = "E_HARDLINK_TARGET"
E_CROSS_VOLUME = "E_CROSS_VOLUME"
E_SLUG_COLLISION = "E_SLUG_COLLISION"
E_SLUG_INVALID = "E_SLUG_INVALID"
E_OFFLINE_PLACEHOLDER = "E_OFFLINE_PLACEHOLDER"
#: 条件写失败（R2）：目标当前字节的 sha256 与调用方的期望不一致
E_REVISION_CONFLICT = "revision_conflict"

#: 单段名长度上限（字节）
SEGMENT_MAX_BYTES = 80

#: 超过此长度即给路径加 `\\?\` 前缀（用绝对路径长度判定，给根路径留余量）
PATH_SOFT_LIMIT = 240

#: 无前缀时的系统上限（超出会 `WinError 3`）
PATH_HARD_LIMIT = 260

# ---------------------------------------------------------------------------
# Windows 常量（非 Windows 上 `st_file_attributes` / `st_reparse_tag` 不存在，取 0）
# ---------------------------------------------------------------------------

FILE_ATTRIBUTE_REPARSE_POINT = 0x400
FILE_ATTRIBUTE_OFFLINE = 0x1000
FILE_ATTRIBUTE_RECALL_ON_OPEN = 0x40000
FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS = 0x400000

REPARSE_TAG_MOUNT_POINT = 0xA0000003
REPARSE_TAG_SYMLINK = 0xA000000C

#: 云占位（OneDrive 等）属性位：命中即拒绝读取，不隐式触发下载
CLOUD_PLACEHOLDER_BITS = (
    FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS | FILE_ATTRIBUTE_RECALL_ON_OPEN | FILE_ATTRIBUTE_OFFLINE
)

#: 路径里一律禁止的字符（Windows 语义 + 控制字符）
_FORBIDDEN_CHARS = set('<>:"|?*') | {chr(code) for code in range(32)}

#: Windows 保留设备名（含扩展名形式，保守判定）
RESERVED_DEVICE_NAMES: frozenset[str] = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{i}" for i in range(1, 10)}
    | {f"lpt{i}" for i in range(1, 10)}
)



def reserved_slugs() -> frozenset[str]:
    """契约 §2/§4.1 的保留目录名（**从 layout 常量派生**，避免这里再手列一份）。

    `layout` 在模块级 import 本模块，所以这里延迟到调用时导入，避免循环依赖。
    """

    from .adapters.filesystem.layout import CACHE_DIR, FILES_DIR, SPACE_DIR, TEMP_DIR

    return frozenset({FILES_DIR, CACHE_DIR, TEMP_DIR, SPACE_DIR})

#: 契约 §4.1 默认 slug 形态：小写 ASCII 字母数字 + 连字符
SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


class PathGuardError(ValueError):
    """路径防护拒绝。`code` 是 tech-deep-dive 的错误码，`path` 是出问题的物理路径。"""

    def __init__(self, code: str, message: str, path: str = "") -> None:
        self.code = code
        self.message = message
        self.path = path
        super().__init__(f"{code}: {message}")


@dataclass(frozen=True)
class GuardedPath:
    """通过防护的路径。`relative` 是逻辑相对路径（posix 分隔），不是身份。"""

    path: str
    relative: str
    warnings: tuple[str, ...] = ()
    real: str = ""
    stat: os.stat_result | None = None

    @property
    def is_missing(self) -> bool:
        return self.stat is None


@dataclass(frozen=True)
class VerifiedBytes:
    """已复核句柄读出的字节。"""

    data: bytes
    path: str
    warnings: tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# 前缀与卷
# ---------------------------------------------------------------------------


def strip_long_prefix(value: str) -> str:
    r"""剥掉 `\\?\` / `\\.\` 前缀。

    实测 `Path("\\\\?\\C:\\…").resolve()` **保留**前缀：直接拿结果做
    `is_relative_to(root)` 会把合法长路径判成越界（误杀）。比对前先剥。
    """

    if value.startswith("\\\\?\\"):
        body = value[4:]
        if body[:4].upper() == "UNC\\":
            return "\\\\" + body[4:]
        return body
    if value.startswith("\\\\.\\"):
        return value[4:]
    return value


def has_long_prefix(value: str) -> bool:
    return value.startswith("\\\\?\\") or value.startswith("\\\\.\\")


def to_api_path(value: str) -> str:
    r"""给宿主 API 用的路径：绝对化，必要时加 `\\?\` 前缀（不依赖注册表）。"""

    if has_long_prefix(value):
        return value
    absolute = os.path.abspath(value)
    if len(absolute) >= PATH_SOFT_LIMIT:
        return "\\\\?\\" + absolute
    return absolute


def volume_id(path: str) -> int:
    """路径所在卷的 `st_dev`（路径不存在时向上找最近的存在祖先）。"""

    current = os.path.abspath(strip_long_prefix(path))
    while True:
        try:
            return os.stat(to_api_path(current)).st_dev
        except OSError:
            parent = os.path.dirname(current)
            if parent == current:
                raise
            current = parent


def same_volume(left: str, right: str) -> bool:
    """两个路径是否同卷（跨卷 `os.replace` 必失败：实测 `errno=18 / winerror=17`）。"""

    return volume_id(left) == volume_id(right)


#: 任务书里的名字（`_same_volume(a, b)`）
_same_volume = same_volume


# ---------------------------------------------------------------------------
# 第一段：逻辑路径语法
# ---------------------------------------------------------------------------


def _check_length(name: str) -> None:
    if len(name.encode("utf-8")) > SEGMENT_MAX_BYTES:
        raise PathGuardError(E_PATH_INVALID, f"单段名超过 {SEGMENT_MAX_BYTES} 字节：{name!r}", name)


def check_entry_name(name: str, *, slug: bool = False) -> str:
    """单个目录项名的合法性（与平台无关的**逻辑**校验，先于任何 syscall）。

    `nul` / `page.` / `page ` 这类名字在 Windows 上是**静默错位**（写进 NUL 设备、
    尾点尾空格被吞），比直接报错更危险，所以必须在落盘前拒绝，不能依赖系统报错。
    """

    if not isinstance(name, str) or not name:
        raise PathGuardError(E_PATH_INVALID, "空名字", str(name))
    if name in (".", ".."):
        raise PathGuardError(E_PATH_INVALID, f"保留的相对段：{name!r}", name)
    for char in name:
        if char in _FORBIDDEN_CHARS:
            raise PathGuardError(E_PATH_INVALID, f"名字含非法字符 {char!r}：{name!r}", name)
    if name[-1] in " .":
        raise PathGuardError(
            E_PATH_INVALID, f"名字不得以点或空格结尾（Windows 会静默吞掉）：{name!r}", name
        )
    if name.split(".")[0].casefold() in RESERVED_DEVICE_NAMES:
        raise PathGuardError(
            E_PATH_INVALID, f"Windows 保留设备名：{name!r}（含扩展名形式一律拒绝）", name
        )
    _check_length(name)
    if slug:
        check_slug(name)
    return name


def check_slug(slug: str) -> str:
    """slug 规则（契约 §4.1）：小写 ASCII 字母/数字/连字符；保留名另禁。"""

    check_entry_name(slug)
    if not SLUG_RE.match(slug):
        raise PathGuardError(
            E_SLUG_INVALID,
            f"slug 必须是 ASCII 小写字母数字与连字符（不得有下划线/点/大写）：{slug!r}",
            slug,
        )
    reserved = reserved_slugs()
    if slug in reserved or slug.casefold() in reserved:
        raise PathGuardError(E_SLUG_INVALID, f"保留目录名不能作为子 Page slug：{slug!r}", slug)
    return slug


def logical_parts(value: str, *, slug: bool = False) -> tuple[str, ...]:
    """逻辑相对路径 → 分段。任何可疑形态一律拒绝（fail-closed）。"""

    if not isinstance(value, str) or not value:
        raise PathGuardError(E_PATH_INVALID, "逻辑路径不能为空", str(value))
    if value.startswith(("/", "\\")):
        raise PathGuardError(E_PATH_INVALID, f"逻辑路径必须是相对路径：{value!r}", value)
    if len(value) >= 2 and value[1] == ":":
        raise PathGuardError(E_PATH_INVALID, f"逻辑路径不得带盘符：{value!r}", value)
    if value.startswith("\\\\"):
        raise PathGuardError(E_PATH_INVALID, f"逻辑路径不得是 UNC：{value!r}", value)
    parts: list[str] = []
    for raw in value.replace("\\", "/").split("/"):
        if raw in ("", "."):
            continue
        if raw == "..":
            raise PathGuardError(
                E_PATH_INVALID, f"逻辑路径不需要 '..'（fail-closed 直接拒绝）：{value!r}", value
            )
        parts.append(check_entry_name(raw, slug=slug))
    if not parts:
        raise PathGuardError(E_PATH_INVALID, f"逻辑路径没有有效段：{value!r}", value)
    return tuple(parts)


# ---------------------------------------------------------------------------
# 第二段：逐组件物理审计
# ---------------------------------------------------------------------------


def _real(value: str) -> str:
    """规范化真实路径：绝对化（长路径加前缀）→ realpath → 剥前缀 → normcase。"""

    api = to_api_path(value)
    try:
        resolved = os.path.realpath(api)
    except OSError:  # pragma: no cover - 极少数宿主怪癖
        resolved = os.path.abspath(strip_long_prefix(api))
    return os.path.normcase(strip_long_prefix(resolved))


def describe_reparse(tag: int) -> str:
    if tag == REPARSE_TAG_MOUNT_POINT:
        return "junction"
    if tag == REPARSE_TAG_SYMLINK:
        return "symlink"
    if tag:
        return f"reparse(0x{tag:08X})"
    return "reparse"


def reparse_tag(path: str) -> int:
    """该路径的重解析标签（非重解析点返回 0）。

    用 `st_reparse_tag` 而不是 `os.path.islink`：实测 junction 的 `islink` 是 `False`，
    只有 `st_file_attributes & 0x400` / `st_reparse_tag` 能看见它。
    """

    try:
        info = os.stat(to_api_path(path), follow_symlinks=False)
    except OSError:
        return 0
    if not file_attributes(info) & FILE_ATTRIBUTE_REPARSE_POINT:
        return 0
    return int(getattr(info, "st_reparse_tag", 0) or 0)


def file_attributes(info: os.stat_result) -> int:
    """`st_file_attributes`（非 Windows 或合成 stat 对象上可能缺失/为 None）。"""

    return int(getattr(info, "st_file_attributes", 0) or 0)


def is_cloud_placeholder(info: os.stat_result) -> bool:
    """云占位（OneDrive 等）判定：命中即拒绝读取，**不隐式触发下载**。"""

    return bool(file_attributes(info) & CLOUD_PLACEHOLDER_BITS)


def resolve_inside(
    root: str,
    value: str,
    *,
    writing: bool = False,
    allow_internal_links: bool = True,
    allow_hardlinks: bool = False,
    expect: str = "file",
    may_be_missing: bool = False,
) -> GuardedPath:
    """逐组件审计一个逻辑相对路径，返回通过防护的物理路径。

    - `writing=True`：拒绝**任何**重解析点、拒绝 `st_nlink > 1`（写穿边界）。
    - `writing=False`：允许根内链接（告警 `internal-reparse:<段>`），根外链接拒绝，
      末段是链接一律拒绝（必须指向真实文件）；硬链接只告警。
    - `allow_hardlinks=True`：**显式**放行 `st_nlink > 1`（blob-transport `lfs-dedup`：
      工作树对象与 `.git/lfs` 共享字节——CoW 克隆或硬链接）。放行时计入告警 `hardlink:<段>`，
      其余防护（重解析点/越界/云占位）不变。默认关闭 = 维持零去重语义下的写穿防护。
    - `expect` ∈ {file, dir, any}：末段类型要求。
    - `may_be_missing`：末段允许不存在（新建目录/文件时用）。
    """

    parts = logical_parts(value)
    root_raw = strip_long_prefix(root)
    root_api = to_api_path(root_raw)
    try:
        root_info = os.stat(root_api, follow_symlinks=False)
    except OSError as exc:
        raise PathGuardError(E_PATH_MISSING, f"根目录不可读：{root_raw}（{exc}）", root_raw) from exc
    if not stat_module.S_ISDIR(root_info.st_mode):
        raise PathGuardError(E_PATH_INVALID, f"根路径不是目录：{root_raw}", root_raw)
    root_real = _real(root_raw)

    warnings: list[str] = []
    current = root_raw
    final_info: os.stat_result | None = None
    tail: list[str] = []

    for index, part in enumerate(parts):
        candidate = os.path.join(current, part)
        api = to_api_path(candidate)
        last = index == len(parts) - 1
        if tail:
            # 前面已经确认「从这里开始都不存在」（写路径要新建），后续组件只剩名字校验
            tail.append(part)
            continue
        try:
            info = os.stat(api, follow_symlinks=False)
        except FileNotFoundError as exc:
            if writing or may_be_missing:
                # 写路径允许缺尾（新建目录/文件）：名字已过 logical_parts，逐段建即可
                tail.append(part)
                continue
            raise PathGuardError(E_PATH_MISSING, f"路径不存在：{part!r}（{candidate}）", candidate) from exc
        except NotADirectoryError as exc:
            raise PathGuardError(
                E_PATH_INVALID, f"中间组件不是目录：{part!r}（{candidate}）", candidate
            ) from exc
        except OSError as exc:
            raise PathGuardError(
                E_PATH_INVALID, f"无法读取路径状态：{part!r}（{candidate}）", candidate
            ) from exc

        attributes = file_attributes(info)
        tag = (
            int(getattr(info, "st_reparse_tag", 0) or 0)
            if attributes & FILE_ATTRIBUTE_REPARSE_POINT
            else 0
        )
        if tag or attributes & FILE_ATTRIBUTE_REPARSE_POINT:
            label = describe_reparse(tag)
            if writing:
                raise PathGuardError(
                    E_PATH_ESCAPE, f"写入不跟随重解析点（{label}）：{part!r}", candidate
                )
            if not allow_internal_links:
                raise PathGuardError(E_PATH_ESCAPE, f"不允许重解析点（{label}）：{part!r}", candidate)
            if not os.path.exists(api):
                raise PathGuardError(
                    E_PATH_MISSING, f"链接目标不存在（悬空 {label}）：{part!r}", candidate
                )
            target_real = _real(candidate)
            if target_real != root_real and not target_real.startswith(root_real + os.sep):
                raise PathGuardError(
                    E_PATH_ESCAPE, f"重解析点逃逸到根外（{label} → {target_real}）：{part!r}", candidate
                )
            if last:
                raise PathGuardError(
                    E_PATH_ESCAPE, f"末段是链接（{label}），必须指向真实文件：{part!r}", candidate
                )
            warnings.append(f"internal-reparse:{part}")
            current = strip_long_prefix(os.path.realpath(api))
            final_info = None
            continue

        current = candidate
        if last:
            final_info = info
            if info.st_nlink > 1:
                if writing:
                    if allow_hardlinks:
                        warnings.append(f"hardlink:{part}")
                    else:
                        raise PathGuardError(
                            E_HARDLINK_TARGET,
                            f"目标有 {info.st_nlink} 个硬链接，写入会穿透边界：{part!r}",
                            candidate,
                        )
                else:
                    warnings.append(f"hardlink:{part}")

    if tail:
        current = os.path.join(current, *tail)

    if expect != "any" and final_info is not None:
        is_dir = stat_module.S_ISDIR(final_info.st_mode)
        if expect == "file" and is_dir:
            raise PathGuardError(E_PATH_INVALID, f"目标是目录而非文件：{current}", current)
        if expect == "dir" and not is_dir:
            raise PathGuardError(E_PATH_INVALID, f"目标不是目录：{current}", current)
    if expect == "file" and final_info is None and not (writing or may_be_missing):
        raise PathGuardError(E_PATH_MISSING, f"文件不存在：{value!r}", current)

    return GuardedPath(
        path=to_api_path(current),
        relative="/".join(parts),
        warnings=tuple(warnings),
        real=_real(current),
        stat=final_info,
    )


def _inside(path: str, root: str, **kwargs: object) -> GuardedPath:
    """任务书命名的薄包装：`_inside(path, root)` = `resolve_inside(root, path)`。

    默认语义 = 读路径（允许根内链接、硬链接告警不阻断）：硬链接是**合法别名**，
    同一物理文件可以有多个目录项，读它不是越界（写才是，见 `writing=True`）。
    """

    return resolve_inside(root, path, **kwargs)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 第三段：身份复核（TOCTOU 加固）
# ---------------------------------------------------------------------------


#: 测试缝合点：`read_guarded` 的「打开前 stat」走这个引用，测试可临时替换以模拟 TOCTOU 窗口
_STAT = os.stat


def stat_guarded(
    root: str, value: str, *, dir_cache: dict[str, str] | None = None
) -> os.stat_result | None:
    """只取**状态**（不读字节）的防护查询： 校验目录缓存的比较底座。

  与 :func:`read_guarded` 的差别只在「不需要打开文件」：逐组件 `os.stat` +
  重解析点拒绝 + 云占位拒绝，末段允许不存在（返回 `None`）。

  性能边界（为什么单独一个函数）：`resolve_inside` 每个组件都做一次
  `_real()`（`getfinalpathname`），829MB Space 上实测 11156 次、占 load 的 ~0.6s。
  这里对普通目录/文件**免去 realpath**；一旦遇到任何重解析点就退回完整防护
  （`resolve_inside`），所以安全语义不打折，只是「无链接树」的快路径。

  `dir_cache`：同一次遍历内复用已审计过的父目录（逻辑相对路径 → 物理 API 路径）。
  调用方负责只在一棵树的一次扫描内复用它（目录被换成链接后缓存就旧了）。
  """

    parts = logical_parts(value)
    root_raw = strip_long_prefix(root)
    root_api = to_api_path(root_raw)
    try:
        root_info = os.stat(root_api, follow_symlinks=False)
    except OSError as exc:
        raise PathGuardError(E_PATH_MISSING, f"根目录不可读：{root_raw}（{exc}）", root_raw) from exc
    if not stat_module.S_ISDIR(root_info.st_mode):
        raise PathGuardError(E_PATH_INVALID, f"根路径不是目录：{root_raw}", root_raw)

    current = root_api
    prefix = ""
    for name in parts[:-1]:
        prefix = f"{prefix}/{name}" if prefix else name
        if dir_cache is not None and prefix in dir_cache:
            current = dir_cache[prefix]
            continue
        api = to_api_path(os.path.join(current, name))
        try:
            info = os.stat(api, follow_symlinks=False)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise PathGuardError(
                E_PATH_INVALID, f"无法读取路径状态：{name!r}（{api}）", api
            ) from exc
        if file_attributes(info) & FILE_ATTRIBUTE_REPARSE_POINT:
            return _stat_via_full_guard(root, value)
        if not stat_module.S_ISDIR(info.st_mode):
            raise PathGuardError(E_PATH_INVALID, f"中间组件不是目录：{name!r}（{api}）", api)
        current = api
        if dir_cache is not None:
            dir_cache[prefix] = api

    leaf = to_api_path(os.path.join(current, parts[-1])) if parts else root_api
    try:
        info = os.stat(leaf, follow_symlinks=False)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise PathGuardError(E_PATH_INVALID, f"无法读取路径状态：{value!r}（{exc}）", leaf) from exc
    if file_attributes(info) & FILE_ATTRIBUTE_REPARSE_POINT:
        return _stat_via_full_guard(root, value)
    if is_cloud_placeholder(info):
        raise PathGuardError(
            E_OFFLINE_PLACEHOLDER,
            f"云占位文件未在本机（不隐式下载）：{value}（先设为「始终保留在此设备」）",
            leaf,
        )
    return info


def _stat_via_full_guard(root: str, value: str) -> os.stat_result | None:
    """快路径遇到重解析点时的兜底：走完整逐组件审计（内部链接/越界判定全保留）。"""

    try:
        guarded = resolve_inside(root, value)
    except PathGuardError as exc:
        if exc.code == E_PATH_MISSING:
            return None
        raise
    return guarded.stat


def read_guarded(root: str, value: str, *, max_bytes: int | None = None) -> VerifiedBytes:
    """校验 → 打开 → `fstat` 复核身份 → 从**已复核句柄**读全部字节。"""

    guarded = resolve_inside(root, value)
    api = to_api_path(guarded.path)
    try:
        before = _STAT(api, follow_symlinks=False)
    except OSError as exc:  # pragma: no cover - 刚校验过，仍失败说明并发删除
        raise PathGuardError(E_PATH_MISSING, f"文件在复核前消失：{value!r}", guarded.path) from exc
    if is_cloud_placeholder(before):
        raise PathGuardError(
            E_OFFLINE_PLACEHOLDER,
            f"云占位文件未在本机（不隐式下载）：{guarded.relative}（先设为「始终保留在此设备」）",
            guarded.path,
        )
    fd = os.open(api, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    try:
        after = os.fstat(fd)
        if (after.st_ino, after.st_dev) != (before.st_ino, before.st_dev):
            raise PathGuardError(
                E_PATH_CHANGED,
                f"校验与打开之间身份变了（{before.st_ino} → {after.st_ino}）：{guarded.relative}",
                guarded.path,
            )
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            total += len(chunk)
            if max_bytes is not None and total > max_bytes:
                raise PathGuardError(
                    E_PATH_INVALID, f"文件超过允许上限 {max_bytes} 字节：{guarded.relative}", guarded.path
                )
            chunks.append(chunk)
    finally:
        os.close(fd)
    return VerifiedBytes(data=b"".join(chunks), path=guarded.path, warnings=guarded.warnings)


def write_guarded(
    root: str,
    value: str,
    data: bytes,
    *,
    if_match_sha256: str | None = None,
) -> GuardedPath:
    """写入一个**已存在或待新建**的文件：暂存 → 同卷 `os.replace` 发布。

        `if_match_sha256`：写入前先复核目标**当前**字节的 sha256，
        与期望不一致即以 `revision_conflict` 拒绝（一个字节都不写）。两种期望值：

        - 64 位小写 hex：要求目标存在且摘要相等；
        - `MATCH_ABSENT`（`"absent"`）：要求目标**不存在**（归档切片的「只创建一次」语义）。

        残余窗口（如实声明）：摘要复核与 `os.replace` 之间仍有极短间隔；本层的条件是
        「单写者前提下可用的乐观锁」，不是跨进程互斥（与 fsops 其余部分的 TOCTOU 口径一致）。
        
    """

    if if_match_sha256 is not None:
        current = sha256_if_exists(root, value)
        if if_match_sha256 == MATCH_ABSENT:
            if current is not None:
                raise PathGuardError(
                    E_REVISION_CONFLICT,
                    f"条件写要求目标不存在，但已存在（sha256 {current[:12]}…）：{value}",
                    value,
                )
        elif current != if_match_sha256:
            raise PathGuardError(
                E_REVISION_CONFLICT,
                f"条件写失败：期望 sha256 {if_match_sha256[:12]}…，"
                f"实际 {'<不存在>' if current is None else current[:12] + '…'}：{value}",
                value,
            )
    guarded = resolve_inside(root, value, writing=True, may_be_missing=True)
    parent = os.path.dirname(guarded.path) or "."
    try:
        os.makedirs(to_api_path(parent), exist_ok=True)
    except OSError as exc:
        raise PathGuardError(E_PATH_INVALID, f"无法创建父目录：{parent}（{exc}）", parent) from exc
    # 父目录建好后重新审计一次（新建的中间目录也要过 reparse 检查）
    resolve_inside(root, value, writing=True, expect="any", may_be_missing=True)
    staging = stage_bytes(guarded.path, data)
    publish_staged(staging, guarded.path)
    return guarded


#: `write_guarded(if_match_sha256=...)` 的「要求不存在」哨兵值
MATCH_ABSENT = "absent"


def sha256_if_exists(root: str, value: str) -> str | None:
    """目标文件的 sha256；不存在返回 None（读路径防护照常生效，不可读不算不存在）。"""

    try:
        payload = read_guarded(root, value).data
    except PathGuardError as exc:
        if exc.code == E_PATH_MISSING:
            return None
        raise
    return hashlib.sha256(payload).hexdigest()


# ---------------------------------------------------------------------------
# 第四段：暂存与发布（同卷）
# ---------------------------------------------------------------------------


def stage_bytes(target: str, data: bytes, *, staging_dir: str | None = None) -> str:
    r"""把字节写进暂存文件（默认与目标同目录 ⇒ 同卷）。返回暂存路径。

    `\\?\` 前缀在这里生效：无前缀时 >260 字符的路径会 `WinError 3`。
    """

    directory = staging_dir or (os.path.dirname(os.path.abspath(strip_long_prefix(target))) or ".")
    try:
        os.makedirs(to_api_path(directory), exist_ok=True)
    except OSError as exc:
        raise PathGuardError(E_PATH_INVALID, f"暂存目录不可建：{directory}（{exc}）", directory) from exc
    name = f".stage-{os.getpid()}-{secrets.token_hex(6)}"
    path = os.path.join(directory, name)
    fd = os.open(
        to_api_path(path),
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
        0o666,
    )
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
        handle.flush()
        # 只 fsync 文件句柄；Windows 打不开目录句柄（实测 PermissionError），不抄 POSIX 的 fsync(dir)
        os.fsync(handle.fileno())
    return path


def publish_staged(staging: str, target: str) -> None:
    """把暂存文件发布到目标位置（同卷 = 原子替换）。"""

    if not same_volume(staging, target):
        raise PathGuardError(
            E_CROSS_VOLUME,
            f"暂存与目标不同卷，无法原子替换（把暂存放进目标目录内）：{staging} → {target}",
            target,
        )
    parent = os.path.dirname(os.path.abspath(strip_long_prefix(target)))
    if not os.path.isdir(to_api_path(parent)):
        raise PathGuardError(E_PATH_MISSING, f"目标父目录不存在：{parent}", parent)
    try:
        os.replace(to_api_path(staging), to_api_path(target))
    except OSError as exc:
        if exc.errno == errno.EXDEV:
            raise PathGuardError(
                E_CROSS_VOLUME, f"跨卷发布被系统拒绝（EXDEV）：{staging} → {target}", target
            ) from exc
        raise PathGuardError(E_PATH_INVALID, f"发布失败：{target}（{exc}）", target) from exc


def atomic_write(target: str, data: bytes, *, staging_dir: str | None = None) -> str:
    """同卷暂存 + 发布，一步完成（目标目录必须已存在）。"""

    staging = stage_bytes(target, data, staging_dir=staging_dir)
    try:
        publish_staged(staging, target)
    except BaseException:
        try:
            os.unlink(to_api_path(staging))
        except OSError:  # pragma: no cover
            pass
        raise
    return target


# ---------------------------------------------------------------------------
# 大小写 / Unicode 归一化 / 冲突检测
# ---------------------------------------------------------------------------


def case_key(name: str) -> str:
    """大小写冲突判定的键：`casefold`（比 `lower` 严：`ß→ss`、`ﬁ→fi`）。

    身份键一律用这个字符串，**不用 `Path`**：实测 `Path("C:/a/B.txt") == Path("c:/A/b.txt")`
    为 `True`，拿 `Path` 做键会静默合并两个不同大小写的名字。
    """

    return unicodedata.normalize("NFC", name).casefold()


def case_collisions(names: Iterable[str]) -> tuple[tuple[str, ...], ...]:
    """同一目录内仅大小写不同的名字分组（每组 ≥2 项才返回）。

    Windows 上这种名字**不可能并存**（后写静默覆盖、`iterdir` 只剩一个），所以这是
    「扫描前防御」而不是「扫描后修复」：分组非空即说明数据来源（另一平台、手工拷入、
    版本库 checkout）与当前卷语义不一致，必须报告。
    """

    groups: dict[str, list[str]] = {}
    for name in names:
        groups.setdefault(case_key(name), []).append(name)
    return tuple(tuple(sorted(group)) for group in groups.values() if len(group) > 1)


def normal_form_conflicts(names: Iterable[str]) -> tuple[tuple[str, ...], ...]:
    """NFC 相同但字节不同的名字分组（NTFS 上可并存，macOS APFS 会合并）。

    这是**跨平台预留告警**，不是结构错误：Windows 允许并存，但不能因此假设
    别的平台也一样。
    """

    groups: dict[str, list[str]] = {}
    for name in names:
        groups.setdefault(unicodedata.normalize("NFC", name), []).append(name)
    return tuple(tuple(sorted(group)) for group in groups.values() if len(group) > 1)


def is_nfc(name: str) -> bool:
    return unicodedata.normalize("NFC", name) == name


# ---------------------------------------------------------------------------
# slug 生成
# ---------------------------------------------------------------------------


def slugify_title(title: str) -> str:
    """标题 → slug 候选（ASCII 兜底策略：非 ASCII 直接丢弃）。

    契约 §4.1 只要求 slug 是物理目录名、**不要求等于标题**；中文标题在这里会得到空串，
    由调用方给 `page-<短哈希>` 这类兜底（见 `fallback_slug`）。
    """

    folded = unicodedata.normalize("NFKC", title or "").casefold()
    out: list[str] = []
    pending_dash = False
    for char in folded:
        if char.isascii() and (char.isalnum()):
            if pending_dash and out:
                out.append("-")
            pending_dash = False
            out.append(char)
        elif char in " -_./":
            pending_dash = True
        # 其余字符（含中文、标点）丢弃
    slug = "".join(out).strip("-")
    while "--" in slug:
        slug = slug.replace("--", "-")
    return slug[: SEGMENT_MAX_BYTES].strip("-")


def fallback_slug(page_id: str) -> str:
    """无 ASCII 可用的标题的兜底 slug：`page-<6 位十六进制>`（稳定、不撞车）。"""

    import hashlib  # 局部导入：只有这里需要

    digest = hashlib.sha256(page_id.encode("utf-8")).hexdigest()[:6]
    return f"page-{digest}"


def unique_slug(base: str, taken: Iterable[str]) -> str:
    """在同一父目录内取唯一 slug（同名则追加 `-2`、`-3`…）。"""

    occupied = {case_key(item) for item in taken}
    if not base:
        base = "page"
    candidate = base
    index = 2
    while case_key(candidate) in occupied:
        candidate = f"{base}-{index}"
        index += 1
    return check_slug(candidate)


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------


def join_relative(*parts: str) -> str:
    """拼逻辑相对路径（posix 分隔），空段忽略。"""

    return "/".join(part for part in parts if part)


def split_relative(value: str) -> tuple[str, ...]:
    if not value:
        return ()
    return tuple(part for part in value.replace("\\", "/").split("/") if part)


def relative_of(root: str, path: str) -> str:
    """物理路径 → 相对根的 posix 路径（剥前缀 + normcase 后比对）。"""

    root_real = _real(root)
    path_real = _real(path)
    if path_real == root_real:
        return ""
    prefix = root_real + os.sep
    if not path_real.startswith(prefix):
        raise PathGuardError(E_PATH_ESCAPE, f"路径不在根内：{path}", path)
    tail = os.path.normcase(path_real)[len(prefix) :]
    normalized = os.path.normpath(strip_long_prefix(tail))
    return normalized.replace(os.sep, "/")


def iter_children(path: str) -> Sequence[os.DirEntry]:
    """列目录（按名字排序；调用方负责大小写冲突检测）。"""

    api = to_api_path(path)
    try:
        with os.scandir(api) as handle:
            entries = list(handle)
    except OSError as exc:
        raise PathGuardError(E_PATH_MISSING, f"目录不可读：{path}（{exc}）", path) from exc
    return sorted(entries, key=lambda entry: entry.name)


# ---------------------------------------------------------------------------
# 受管层共享的宿主原语（追加 / 截尾 / 删除 / 目录枚举）
#
# 这些**不是**路径防护的一部分，只是「受管层唯一的宿主入口」——调用方不直接 import os
# 也能完成追加、截尾、删文件。所有函数都走 `to_api_path`（长路径 `\\?\`）。
# ---------------------------------------------------------------------------


def ensure_dir(path: str) -> str:
    """建目录（含中间层），返回 API 路径。"""

    try:
        os.makedirs(to_api_path(path), exist_ok=True)
    except OSError as exc:
        raise PathGuardError(E_PATH_INVALID, f"目录不可建：{path}（{exc}）", path) from exc
    return to_api_path(path)


def append_bytes(path: str, data: bytes) -> int:
    r"""以 `O_APPEND` 追加字节，`fsync` 后返回写入长度。

    语义约定（store 账本依赖）：

    - `O_APPEND` 保证每次写入落在文件当前末尾（单写者前提下不会覆盖既有字节）；
    - 单次 `os.write` 只保证「写多少算多少」——崩溃可能留下**半行**，读侧按行容错
      （未以换行结尾的尾段不算有效记录）；
    - 不做目录 `fsync`：Windows 打不开目录句柄（实测 `PermissionError`），目录项持久性
      只能依赖 NTFS 元数据日志，本层不承诺掉电后目录项一定落盘。
    """

    api = to_api_path(path)
    fd = os.open(api, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0), 0o666)
    try:
        total = 0
        view = memoryview(data)
        while total < len(data):
            written = os.write(fd, view[total:])
            if written <= 0:  # pragma: no cover - 宿主异常
                raise PathGuardError(E_PATH_INVALID, f"追加写入返回 {written}：{path}", path)
            total += written
        os.fsync(fd)
    finally:
        os.close(fd)
    return total


def truncate_file(path: str, size: int) -> int:
    """把文件截到 `size` 字节（账本修复半行尾段用；不用于改写有效历史）。"""

    api = to_api_path(path)
    try:
        os.truncate(api, size)
    except OSError as exc:
        raise PathGuardError(E_PATH_INVALID, f"截断失败：{path}（{exc}）", path) from exc
    return size


def remove_file(path: str) -> None:
    """删除单个文件（不存在视为已达成目标）。"""

    try:
        os.unlink(to_api_path(path))
    except FileNotFoundError:
        return
    except OSError as exc:
        raise PathGuardError(E_PATH_INVALID, f"删除失败：{path}（{exc}）", path) from exc


def remove_tree(path: str) -> None:
    r"""递归删除目录（`purge` 用；长路径必须加 `\\?\`，见 `fsfix.rmtree_force`）。"""

    import shutil

    api = to_api_path(path)
    if not os.path.exists(api):
        return
    try:
        shutil.rmtree(api)
    except OSError as exc:
        raise PathGuardError(E_PATH_INVALID, f"目录删除失败：{path}（{exc}）", path) from exc


def open_staging(directory: str, *, prefix: str = ".stage") -> tuple[str, "BinaryIO"]:
    r"""在 `directory` 内开一个独占暂存文件，返回 `(路径, 二进制写句柄)`。

    暂存**必须与最终目标同目录/同卷**：跨卷 `os.replace` 实测 `errno=18`（EXDEV）。
    调用方负责 `finish_staging()`（flush + fsync + close）后再 `publish_staged()`。
    """

    ensure_dir(directory)
    name = f"{prefix}-{os.getpid()}-{secrets.token_hex(6)}"
    path = os.path.join(directory, name)
    try:
        handle = open(to_api_path(path), "xb")
    except OSError as exc:
        raise PathGuardError(E_PATH_INVALID, f"暂存文件不可建：{path}（{exc}）", path) from exc
    return path, handle


def finish_staging(handle: "BinaryIO") -> None:
    """flush + fsync + close（Windows 上只 fsync 文件句柄，不 fsync 目录）。"""

    try:
        handle.flush()
        os.fsync(handle.fileno())
    finally:
        handle.close()
