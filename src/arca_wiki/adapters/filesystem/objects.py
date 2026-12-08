"""Page 自持对象存储（version-chain 01 §2.3 / §3）：`<page>/__files__/objects/ab/cd/<sha256>`。

三条锁定语义（工单 01 §2，用户已拍板）：

1. **单一所有者**：对象只属于一个 Page，路径就挂在它自己的 `__files__/objects/` 下；
   不存在 Space 级共享池，因此**零跨页去重**（同 sha 出现在两个 Page 就是两份字节）。
2. **不进 git**：这里是字节域；git 只收文本域（manifest 声明 `storage/objects`）。
3. **内容是地址**：文件名就是裸 64 位小写 sha256，两级分片取前 2/后 2 位。

安全边界不新写一套：逻辑路径校验、逐组件重解析点审计、同卷暂存 + `os.replace` 发布
全部复用 :mod:`arca_wiki.fsops`（本模块只是「Page 对象区」这一层语义）。

同 Page 同 sha 幂等：对象已在位时 `put`/`put_stream` 是 no-op（不重写、不重新暂存）。
"在位"按**写路径**审计（普通文件、非重解析点、`st_nlink==1`）；**内容是否符合地址**由
:func:`probe` / :func:`verify` 判——`probe` 报 `ok=False`（在位但坏了）时，调用方用
`overwrite=True` 重写（自愈）。`put` 自身不做全量回读，避免每次写入都白读一遍。

**LFS 指针（blob-transport B1）**：fresh clone 未 `git lfs pull` 时，对象落点上是指针文本
（`version https://git-lfs.github.com/spec/v1…`）。它不是对象的真实字节，也**不是损坏**：

- :func:`is_lfs_pointer` 只判工作树文件内容（**从不读 `.git/lfs`**）；
- :func:`get` / :func:`measure` 遇到指针抛 :data:`E_OBJECT_NOT_FETCHED`；
- :func:`verify` / :func:`probe` 返回专用状态 `reason="not_fetched"`（`present=False`），
  与 `sha_mismatch`（损坏）严格区分。

这样上层（integrity / `sa verify` / `sa blob status` / portal）能把「未拉取」和「本来就缺」
「内容坏了」分开展示，并提示用户 `git lfs pull`。

**读侧内存**：:func:`measure` / :func:`verify` / :func:`probe` 都走
:func:`_stream_sha256`（逐块 `os.read` + 增量哈希），内存与对象大小无关（常量内存）。
I/O 仍是 O(size)——M2 再考虑 catalog 式的 `size/mtime` 信任缓存，本片不加 `fast` 之类旋钮
（"save 时校验"是唯一默认）。

**显式放行字节共享（blob-transport B3）**：`lfs-dedup` 模式下工作树对象与 `.git/lfs`
**共享字节**——现代 git-lfs 是 CoW 克隆（`st_nlink == 1`），旧式/手工形态是硬链接
（`st_nlink > 1`）。本模块所有带 `st_nlink` 守卫的入口（`probe` / `put` / `put_stream` /
`measure` / `verify` / `get` / `remove`）都接受**显式参数** `allow_hardlinks: bool = False`：

- 默认 `False` = 维持零去重语义（`st_nlink > 1` 判违约）；
- `True` = 放行 nlink 守卫，但仍按 sha 校验字节（坏字节照样被检出）；`put` 的自愈重写走
  暂存 + `os.replace`，会断开硬链接、恢复唯一份。

本模块**不读** `__record__.json` / `blob_transport`（承载层不读业务配置）：模式判定在 arca
侧，此处只接受布尔参数。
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
#: 对象落点是 **未拉取的 LFS 指针文本**（不是真实字节，更不是损坏；提示 `git lfs pull`）
E_OBJECT_NOT_FETCHED = "E_OBJECT_NOT_FETCHED"

#: 对象未拉取的机器可判短名（integrity / probe / verify 的 `reason`）
REASON_NOT_FETCHED = "not_fetched"

#: Git LFS 指针首行（规范 v1）；只判工作树文件内容的开头，不读 `.git/lfs`
LFS_POINTER_PREFIX = b"version https://git-lfs.github.com/spec/v1"
#: 指针判读窗口（规范指针 ≤ 1 KiB；`oid` 行必须落在此窗口内）
LFS_POINTER_PROBE_BYTES = 1024
#: 指针的 oid 行：`oid sha256:<64 位小写 hex>`（只在判读窗口内找）。
#: 尾边界 `(?![0-9a-f])`：65 位及更长的 hex 串不是合法 oid（否则前半截会误判成指针）。
_LFS_OID_RE = re.compile(rb"oid sha256:[0-9a-f]{64}(?![0-9a-f])")

#: 流式读写块大小（1 MiB，与 fsops.read_guarded 同口径）
DEFAULT_CHUNK = 1 << 20

#: 对象名 = 裸 64 位小写十六进制（内容寻址，不接受其它形态；`\Z` 拒绝尾随换行）
SHA256_RE = re.compile(r"^[0-9a-f]{64}\Z")

#: 两级分片的每段长度与字符集（同样 `\Z`：分片名不得夹带尾随换行）
_SHARD_RE = re.compile(r"^[0-9a-f]{2}\Z")

#: 判指针时允许被裁掉的字节（空白 + UTF-8 BOM）；只影响**开头**
_POINTER_TRIM = b" \t\r\n\xef\xbb\xbf"


def is_lfs_pointer(data: bytes | bytearray | memoryview) -> bool:
    """内容是否是 **Git LFS 指针文本**（未 `git lfs pull` 的工作树形态）。

    判定口径（blob-transport 01 §3 / §4.1，B1 初审收严）：

    1. 去掉开头允许的空白与 BOM 后，**首行**必须严格等于
       ``version https://git-lfs.github.com/spec/v1``（允许行尾 CR）；
    2. 其后 ``LFS_POINTER_PROBE_BYTES``（1024）字节内必须存在
       ``oid sha256:<64 位小写 hex>``。

    只有 version 行、没有 oid 的「疑似头」不算指针；真实字节即使恰好以 version 开头，
    没有 oid 同样不算。只做窗口内的文本判读，**从不读 `.git/lfs`**。
    """

    if not isinstance(data, (bytes, bytearray, memoryview)):
        return False
    head = bytes(data).lstrip(_POINTER_TRIM)
    newline = head.find(b"\n")
    first_line = head if newline < 0 else head[:newline]
    if first_line.rstrip(b"\r") != LFS_POINTER_PREFIX:
        return False
    return _LFS_OID_RE.search(head[:LFS_POINTER_PROBE_BYTES]) is not None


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
    - `ok`：在位且**内容 sha 与地址一致**（`present=True, ok=False` = 在位但坏了，应重写）；
    - `reason`：`""`（正常）/ `not_fetched`（落点是未拉取的 LFS 指针，不是损坏）。
    """

    page: str
    sha256: str
    present: bool
    ok: bool
    size: int = 0
    reason: str = ""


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
    """某 Page 的对象区相对路径（`<page>/__files__/objects`）。"""

    return layout.objects_dir_rel(page_rel)


def _root_ref(root: str | os.PathLike[str]) -> str:
    """把调用方给的根（`str` / `Path`）规范成 fsops 接受的字符串形态。"""

    return fsops.strip_long_prefix(str(root))


def _stream_sha256(
    root: str,
    relative: str,
    chunk: int = DEFAULT_CHUNK,
    *,
    allow_hardlinks: bool = False,
) -> tuple[str, int]:
    """流式读一份受管文件并增量算 sha256（**常量内存**）。

    与 :func:`fsops.read_guarded` 的区别只在「不把整份字节拼进内存」：同样走
    `resolve_inside` 逐组件审计 + 打开前 `stat` 复核（云占位拒绝、TOCTOU 身份复核），
    只是把 `os.read` 的块直接喂给 `hashlib`。

    首个数据块即判 LFS 指针：命中抛 :data:`E_OBJECT_NOT_FETCHED`（未拉取不是损坏）。

    `allow_hardlinks=False`（默认）时，`st_nlink > 1` 抛 `E_HARDLINK_TARGET`（写穿边界）；
    判定顺序是**先指针、后硬链接**：硬链接的未拉取指针应报 `not_fetched`（可恢复），
    而不是硬链接违约。`True` 时放行硬链接（`lfs-dedup` 正常工作形态），字节照常按 sha 校验。
    """

    guarded = fsops.resolve_inside(root, relative)
    api = fsops.to_api_path(guarded.path)
    try:
        before = os.stat(api, follow_symlinks=False)
    except OSError as exc:  # pragma: no cover - 刚校验过，仍失败说明并发删除
        raise fsops.PathGuardError(
            fsops.E_PATH_MISSING, f"对象在复核前消失：{relative!r}", guarded.path
        ) from exc
    if fsops.is_cloud_placeholder(before):
        raise fsops.PathGuardError(
            fsops.E_OFFLINE_PLACEHOLDER,
            f"云占位对象未在本机（不隐式下载）：{guarded.relative}",
            guarded.path,
        )
    hardlink_violation = before.st_nlink > 1 and not allow_hardlinks
    fd = os.open(api, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    digest = hashlib.sha256()
    size = 0
    try:
        after = os.fstat(fd)
        if (after.st_ino, after.st_dev) != (before.st_ino, before.st_dev):
            raise fsops.PathGuardError(
                fsops.E_PATH_CHANGED,
                f"对象在防护与打开之间身份变了：{guarded.relative}",
                guarded.path,
            )
        first = True
        while True:
            # 首块至少覆盖指针判读窗口（与 `chunk` 无关）：小 chunk 也要能识别 LFS 指针
            block = os.read(fd, max(chunk, LFS_POINTER_PROBE_BYTES) if first else chunk)
            if not block:
                break
            if first:
                # LFS 指针 = 未拉取，不是损坏：首个数据块就足以判首行 + oid
                first = False
                if is_lfs_pointer(block):
                    raise fsops.PathGuardError(
                        E_OBJECT_NOT_FETCHED,
                        f"对象是未拉取的 LFS 指针（不是真实字节，执行 git lfs pull）：{guarded.relative}",
                        guarded.path,
                    )
                if hardlink_violation:
                    raise fsops.PathGuardError(
                        fsops.E_HARDLINK_TARGET,
                        f"对象有 {before.st_nlink} 个硬链接（当前模式要求对象为唯一一份；"
                        f"lfs-dedup 请以 allow_hardlinks=True 调用）：{guarded.relative}",
                        guarded.path,
                    )
            digest.update(block)
            size += len(block)
        if first and hardlink_violation:  # 空文件：没有首块可判指针，直接按硬链接违约
            raise fsops.PathGuardError(
                fsops.E_HARDLINK_TARGET,
                f"对象有 {before.st_nlink} 个硬链接（当前模式要求对象为唯一一份；"
                f"lfs-dedup 请以 allow_hardlinks=True 调用）：{guarded.relative}",
                guarded.path,
            )
    finally:
        os.close(fd)
    return digest.hexdigest(), size


def object_rel(page_rel: str, sha256: str) -> str:
    """某 Page 内一份对象相对路径：`<page>/__files__/objects/ab/cd/<sha256>`。"""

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


def get(
    root: str,
    page: str,
    sha256: str,
    *,
    max_bytes: int | None = None,
    allow_hardlinks: bool = False,
) -> bytes:
    """读一份对象字节，并**复核内容寻址**（读到的字节 sha 必须等于地址）。

    落点是未拉取的 LFS 指针时抛 :data:`E_OBJECT_NOT_FETCHED`（不是 :data:`E_OBJECT_CORRUPT`）。
    `allow_hardlinks=False`（默认）时硬链接对象抛 `E_HARDLINK_TARGET`；`True` 放行
    （`lfs-dedup` 下工作树对象就是硬链接），字节仍按 sha 校验。
    **判序先指针、后硬链接**（与 `measure` / `verify` 一致）：硬链接的未拉取指针报
    `E_OBJECT_NOT_FETCHED`，不误报成硬链接违约。
    """

    relative = object_rel(page, sha256)
    root_ref = _root_ref(root)
    _reject_hardlink(root_ref, relative, allow_hardlinks)
    payload = fsops.read_guarded(root_ref, relative, max_bytes=max_bytes)
    if is_lfs_pointer(payload.data):
        raise fsops.PathGuardError(
            E_OBJECT_NOT_FETCHED,
            f"对象是未拉取的 LFS 指针（不是真实字节，执行 git lfs pull）：{relative}",
            relative,
        )
    actual = hashlib.sha256(payload.data).hexdigest()
    if actual != sha256:
        raise fsops.PathGuardError(
            E_OBJECT_CORRUPT,
            f"对象字节与地址不符（地址 {sha256[:12]}…，实际 {actual[:12]}…）：{relative}",
            relative,
        )
    return payload.data


def measure(
    root: str,
    page: str,
    sha256: str,
    *,
    chunk: int = DEFAULT_CHUNK,
    allow_hardlinks: bool = False,
) -> tuple[bool, str, int]:
    """**读路径**测量：流式读一份对象并增量算 sha（常量内存）。

    返回 `(present, actual_sha256, size)`：

    - `present=False`：对象不在位（`actual_sha256=""`，`size=0`）；
    - `present=True`：`actual_sha256` 是实际字节的摘要（可能 != 地址，调用方自己比对）。

    路径防护类错误（逃逸/重解析点/云占位/打开前后身份变化）**不吞**——那不是「对象不存在」，
    是环境问题。内存与对象大小无关：逐块 `os.read`（默认 1 MiB）+ 增量哈希；I/O 仍是
    O(size)（M2 再考虑 `size/mtime` 信任缓存来省读）。

    落点是未拉取的 LFS 指针时抛 :data:`E_OBJECT_NOT_FETCHED`（专用状态，不是损坏）；
    调用方若要「不抛」的形态请用 :func:`verify` / :func:`probe`。
    `allow_hardlinks=False`（默认）时硬链接对象抛 `E_HARDLINK_TARGET`；`True` 放行
    （`lfs-dedup`），字节仍按 sha 校验。
    """

    check_sha256(sha256)
    relative = object_rel(page, sha256)
    try:
        actual, size = _stream_sha256(
            _root_ref(root), relative, chunk, allow_hardlinks=allow_hardlinks
        )
    except fsops.PathGuardError as exc:
        if exc.code == fsops.E_PATH_MISSING:
            return False, "", 0
        raise
    return True, actual, size


def verify(
    root: str, page: str, sha256: str, *, allow_hardlinks: bool = False
) -> VerifyResult:
    """完整性判定：`present`（在位否）与 `ok`（字节 sha 对得上否）。

    `reason`：`""`（正常）/ `missing`（不在位）/ `sha_mismatch`（在位但内容不符）/
    `not_fetched`（落点是未拉取的 LFS 指针——**不是损坏**，执行 `git lfs pull` 可恢复）/
    `hardlink_target`（对象是硬链接，且本次调用未放行——零去重模式下的违约）。
    路径防护类错误（逃逸/重解析点/云占位）**不吞**——那不是「对象不存在」，是环境问题。
    读字节走 :func:`measure`（流式、常量内存）。
    """

    try:
        present, actual, size = measure(
            root, page, sha256, allow_hardlinks=allow_hardlinks
        )
    except fsops.PathGuardError as exc:
        if exc.code == E_OBJECT_NOT_FETCHED:
            return VerifyResult(
                page=page,
                sha256=sha256,
                present=False,
                ok=False,
                reason=REASON_NOT_FETCHED,
            )
        if exc.code == fsops.E_HARDLINK_TARGET:
            return VerifyResult(
                page=page,
                sha256=sha256,
                present=True,
                ok=False,
                reason="hardlink_target",
            )
        raise
    if not present:
        return VerifyResult(page=page, sha256=sha256, present=False, ok=False, reason="missing")
    if actual != sha256:
        return VerifyResult(
            page=page, sha256=sha256, present=True, ok=False, size=size, reason="sha_mismatch"
        )
    return VerifyResult(page=page, sha256=sha256, present=True, ok=True, size=size)


def probe(
    root: str, page: str, sha256: str, *, allow_hardlinks: bool = False
) -> ProbeResult:
    """**写路径语义**的「对象在位」探测（`save_space` 双写的 no-op 判定）。

    与 :func:`exists`（读路径 `stat_guarded`）的差别就是本函数存在的理由：

    - 末段必须是**普通文件**、非重解析点、`st_nlink == 1`（否则抛 `PathGuardError`，
      与 `put` 的写路径审计同口径——硬链接 = 字节被共享，重解析点 = 可能写穿边界）；
      `allow_hardlinks=True`（`lfs-dedup`）时放行 `st_nlink > 1`，其余审计不变；
    - 在位还必须**内容对得上**：:func:`measure` **流式**读并重算 sha（常量内存），
      `ok=False` 表示「在位但坏了」，调用方应带 `overwrite=True` 重写（自愈）。

    P3-1：旧实现 `get` 全量读回再算 sha（大 blob 每次 save 全量入内存）；现在改为流式
    读 + 增量哈希，I/O 次数不变（仍是 O(size) 读，M2 再考虑 catalog 式信任缓存）。

    落点是未拉取的 LFS 指针时返回 `present=False, ok=False, reason="not_fetched"`
    （`present=False` 表示「不是可用字节」；与目录/硬链接等写路径拒绝不同，指针不抛）。
    """

    check_sha256(sha256)
    root = _root_ref(root)
    relative = object_rel(page, sha256)
    guard = fsops.resolve_inside(
        root,
        relative,
        writing=True,
        allow_hardlinks=allow_hardlinks,
        expect="file",
        may_be_missing=True,
    )
    if guard.stat is None:
        return ProbeResult(page=page, sha256=sha256, present=False, ok=False)
    try:
        present, actual, size = measure(
            root, page, sha256, allow_hardlinks=allow_hardlinks
        )
    except fsops.PathGuardError as exc:
        if exc.code == E_OBJECT_NOT_FETCHED:
            return ProbeResult(
                page=page,
                sha256=sha256,
                present=False,
                ok=False,
                reason=REASON_NOT_FETCHED,
            )
        raise
    if not present:  # pragma: no cover - 刚审计过在位，极端并发删除
        return ProbeResult(page=page, sha256=sha256, present=False, ok=False)
    return ProbeResult(page=page, sha256=sha256, present=True, ok=(actual == sha256), size=size)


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
    allow_hardlinks: bool = False,
) -> PutResult:
    """写入一段字节。`sha256` 给定时用于**校验**（不符即拒写、不留残片）。

    `overwrite=True`：跳过幂等快路径，**总是重写**（自愈「在位但内容不符」的对象）；
    目标落点仍走写路径审计（硬链接/重解析点照样拒，除非 `allow_hardlinks=True`）。
    `allow_hardlinks=True`（`lfs-dedup`）放行既有的硬链接落点：`overwrite` 用暂存 +
    `os.replace` 发布，会断开硬链接、恢复唯一份。
    """

    payload = bytes(data)
    return _put_blocks(
        root,
        page,
        [payload],
        sha256=sha256,
        overwrite=overwrite,
        allow_hardlinks=allow_hardlinks,
    )


def put_stream(
    root: str,
    page: str,
    source: BinaryIO,
    *,
    sha256: str | None = None,
    chunk: int = DEFAULT_CHUNK,
    overwrite: bool = False,
    allow_hardlinks: bool = False,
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

    return _put_blocks(
        root,
        page,
        blocks(),
        sha256=sha256,
        overwrite=overwrite,
        allow_hardlinks=allow_hardlinks,
    )


def _put_blocks(
    root: str,
    page: str,
    blocks: Iterable[bytes],
    *,
    sha256: str | None = None,
    overwrite: bool = False,
    allow_hardlinks: bool = False,
) -> PutResult:
    """`put` / `put_stream` 的共同实现：逐块写暂存 + 边算 sha + 幂等 + 原子发布。"""

    expected = None if sha256 is None else check_sha256(sha256)
    root = _root_ref(root)
    if expected is not None:
        # 写路径审计（硬链接/重解析点/目录占位在这里就拒），顺带做幂等快路径
        info = _audit_target(
            root, object_rel(page, expected), allow_hardlinks=allow_hardlinks
        )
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
        if not overwrite and (
            _audit_target(root, relative, allow_hardlinks=allow_hardlinks) is not None
        ):
            fsops.remove_file(staging)  # 幂等命中：已有一模一样的字节
            return PutResult(page=page, sha256=actual, size=size, relative=relative, published=False)
        _publish_object(root, relative, staging, allow_hardlinks=allow_hardlinks)
    except BaseException:
        fsops.remove_file(staging)
        raise
    return PutResult(page=page, sha256=actual, size=size, relative=relative, published=True)


def copy_out(
    root: str,
    page: str,
    sha256: str,
    destination: str | os.PathLike[str],
    *,
    allow_hardlinks: bool = False,
) -> str:
    """把一份对象字节**原样**导出到对象区之外（导出先校验内容寻址）。"""

    data = get(root, page, sha256, allow_hardlinks=allow_hardlinks)
    target = str(destination)
    fsops.atomic_write(target, data)
    return target


def remove(
    root: str, page: str, sha256: str, *, allow_hardlinks: bool = False
) -> bool:
    """删除一份对象字节（Page GC 的 purge 用）。不在位返回 `False`（幂等）。

    **写路径审计**（与 `put` / `probe` 同口径）：末段必须是普通文件、非重解析点、
    `st_nlink == 1`——硬链接对象的字节被共享，删除它会穿透到另一个拥有者
    （`E_HARDLINK_TARGET`）；目录/重解析点同样 fail-closed，不把「删不掉」伪装成
    「本来就不在」。`allow_hardlinks=True`（`lfs-dedup`）放行硬链接：只 unlink 工作树
    这一条目录项，`.git/lfs` 缓存里的另一条链接保留。
    """

    check_sha256(sha256)
    root_ref = _root_ref(root)
    relative = object_rel(page, sha256)
    # 先做读路径存在性/云占位检查（不在位 → 幂等 False；占位 → 明确错误）
    if fsops.stat_guarded(root_ref, relative) is None:
        return False
    # 写路径审计：硬链接/重解析点/目录占位一律 fail-closed（与 put/probe 同口径）
    guard = fsops.resolve_inside(
        root_ref,
        relative,
        writing=True,
        allow_hardlinks=allow_hardlinks,
        expect="file",
        may_be_missing=True,
    )
    if guard.stat is None:  # pragma: no cover - 两次审计之间被删
        return False
    fsops.remove_file(guard.path)
    return True


# ---------------------------------------------------------------------------
# 内部
# ---------------------------------------------------------------------------


def _reject_hardlink(root: str, relative: str, allow_hardlinks: bool) -> None:
    """读路径入口的硬链接守卫（`get` 用）：默认拒绝 `st_nlink > 1`，放行时 no-op。

    判序**先指针、后硬链接**（与 :func:`measure` / :func:`verify` 对齐）：落点若是
    未拉取的 LFS 指针（指针文件很小，≤ 1 KiB），抛 :data:`E_OBJECT_NOT_FETCHED`
    （可恢复，提示 `git lfs pull`），而不是把「硬链接的未拉取指针」报成 hardlink 违约。

    不存在 → no-op（真正缺失由随后的读报 `E_PATH_MISSING`）；防护类错误（逃逸/重解析点/
    云占位）照常抛出，不在这里吞。
    """

    if allow_hardlinks:
        return
    info = fsops.stat_guarded(root, relative)
    if info is not None and info.st_nlink > 1:
        if _is_pointer_head(root, relative):
            raise fsops.PathGuardError(
                E_OBJECT_NOT_FETCHED,
                f"对象是未拉取的 LFS 指针（不是真实字节，执行 git lfs pull）：{relative}",
                relative,
            )
        raise fsops.PathGuardError(
            fsops.E_HARDLINK_TARGET,
            f"对象有 {info.st_nlink} 个硬链接（当前模式要求对象为唯一一份；"
            f"lfs-dedup 请以 allow_hardlinks=True 调用）：{relative}",
            relative,
        )


def _is_pointer_head(root: str, relative: str) -> bool:
    """只在指针判读窗口内读开头，判断落点是否 LFS 指针（读不到/超窗口 → False）。"""

    try:
        head = fsops.read_guarded(root, relative, max_bytes=LFS_POINTER_PROBE_BYTES)
    except fsops.PathGuardError:
        return False
    return is_lfs_pointer(head.data)


def _audit_target(
    root: str, relative: str, *, allow_hardlinks: bool = False
) -> "os.stat_result | None":
    """**写路径**审计对象落点：返回 stat（不存在为 None）。

    与 `stat_guarded`（读路径）的差别：硬链接、重解析点一律拒绝——对象的字节必须
    单一所有者，硬链接等于把字节共享出去（去重/写穿都是违约）。`allow_hardlinks=True`
    （`lfs-dedup`）放行硬链接，其余（重解析点/越界）不变。
    """

    guard = fsops.resolve_inside(
        root,
        relative,
        writing=True,
        allow_hardlinks=allow_hardlinks,
        expect="any",
        may_be_missing=True,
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


def _publish_object(
    root: str, relative: str, staging: str, *, allow_hardlinks: bool = False
) -> None:
    """把暂存文件发布到对象的最终落点（建分片父目录 → 再审计 → 同卷 `os.replace`）。"""

    guard = fsops.resolve_inside(
        root,
        relative,
        writing=True,
        allow_hardlinks=allow_hardlinks,
        expect="any",
        may_be_missing=True,
    )
    parent = os.path.dirname(guard.path) or "."
    try:
        os.makedirs(fsops.to_api_path(parent), exist_ok=True)
    except OSError as exc:
        raise fsops.PathGuardError(
            fsops.E_PATH_INVALID, f"对象分片目录不可建：{parent}（{exc}）", parent
        ) from exc
    guard = fsops.resolve_inside(
        root,
        relative,
        writing=True,
        allow_hardlinks=allow_hardlinks,
        expect="any",
        may_be_missing=True,
    )
    fsops.publish_staged(staging, guard.path)


__all__ = [
    "DEFAULT_CHUNK",
    "E_OBJECT_CORRUPT",
    "E_OBJECT_DIGEST_MISMATCH",
    "E_OBJECT_NOT_FETCHED",
    "LFS_POINTER_PREFIX",
    "LFS_POINTER_PROBE_BYTES",
    "ObjectRef",
    "ProbeResult",
    "PutResult",
    "REASON_NOT_FETCHED",
    "VerifyResult",
    "check_sha256",
    "copy_out",
    "exists",
    "get",
    "inventory",
    "is_lfs_pointer",
    "measure",
    "object_rel",
    "objects_rel",
    "probe",
    "put",
    "put_stream",
    "remove",
    "verify",
]
