"""`arca_wiki/fsops.py`：四段式路径防护。

用例编号与 `_dev/ark-refoundation/research/tech-deep-dive.md` §3.4 的 F1–F18 **一一对应**
（F1–F18 = 17 条实测用例 + F18 的「不抄 POSIX」约束），另加 slug 规则与辅助原语。
每条用例都真造场景（junction 用 `cmd /c mklink /J`，硬链接用 `os.link`，长路径真的到
285+ 字符），不用 mock 假装。
"""

from __future__ import annotations

import os
import stat as stat_module
import subprocess
import sys

import pytest

import fsfix
from arca_wiki import fsops as P

WINDOWS = sys.platform == "win32"


# ---------------------------------------------------------------------------
# 场景构造工具
# ---------------------------------------------------------------------------


def _space(tmp_path):
    root = tmp_path / "space"
    root.mkdir()
    return root


def _junction(link, target) -> bool:
    """建 junction（不需要管理员）；失败返回 False 由用例 skip。"""

    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True,
        text=True, encoding="utf-8", errors="replace",
    )
    return result.returncode == 0


def _symlink(link, target) -> bool:
    try:
        os.symlink(str(target), str(link))
    except OSError:
        return False
    return True


def _long_file(root, segments: int = 7) -> tuple[str, str]:
    """在 root 下造一条 >260 字符的路径，返回 (绝对路径, 相对 posix 路径)。"""

    chunk = "d" * 40
    current = str(root)
    for index in range(segments):
        current = os.path.join(current, f"{chunk}{index}")
    os.makedirs(P.to_api_path(current))
    deep = os.path.join(current, "deep.txt")
    with open(P.to_api_path(deep), "w", encoding="utf-8") as handle:
        handle.write("deep")
    relative = os.path.relpath(deep, str(root)).replace(os.sep, "/")
    return deep, relative


def _code_of(call) -> str:
    try:
        call()
    except P.PathGuardError as exc:
        return exc.code
    return "OK"


# ---------------------------------------------------------------------------
# F1：正常路径（`.` 段忽略）
# ---------------------------------------------------------------------------


def test_f1_plain_relative_path_passes(tmp_path):
    root = _space(tmp_path)
    fsfix.write_text(root, "a.txt", "x")
    assert P.resolve_inside(str(root), "a.txt").relative == "a.txt"


def test_f1_dot_segment_is_ignored(tmp_path):
    root = _space(tmp_path)
    fsfix.write_text(root, "a.txt", "x")
    assert P.resolve_inside(str(root), "./a.txt").relative == "a.txt"


def test_f1_nested_path_passes(tmp_path):
    root = _space(tmp_path)
    fsfix.write_text(root, "a/b/c.txt", "x")
    guarded = P.resolve_inside(str(root), "a/b/c.txt")
    assert guarded.relative == "a/b/c.txt"
    assert os.path.isfile(guarded.path)


# ---------------------------------------------------------------------------
# F2：`..` / 绝对路径 / UNC 一律 E_PATH_INVALID
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    ["../outside/secret.txt", "sub/../a.txt", "C:/Windows/win.ini", r"\\server\share\x", "/etc/passwd"],
)
def test_f2_escaping_shapes_rejected(tmp_path, value):
    root = _space(tmp_path)
    fsfix.write_text(root, "a.txt", "x")
    assert _code_of(lambda: P.resolve_inside(str(root), value)) == P.E_PATH_INVALID


def test_f2_backslash_relative_still_works(tmp_path):
    """反斜杠不是逃逸：逻辑路径允许两种分隔符，`..` 才是红线。"""

    root = _space(tmp_path)
    fsfix.write_text(root, "a/b.txt", "x")
    assert P.resolve_inside(str(root), r"a\b.txt").relative == "a/b.txt"


# ---------------------------------------------------------------------------
# F3/F4/F6：junction
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not WINDOWS, reason="junction 是 Windows 语义")
def test_f3_junction_escaping_root_rejected(tmp_path):
    root = _space(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    fsfix.write_text(outside, "secret.txt", "secret")
    if not _junction(root / "link", outside):
        pytest.skip("无法创建 junction")
    assert _code_of(lambda: P.resolve_inside(str(root), "link/secret.txt")) == P.E_PATH_ESCAPE


@pytest.mark.skipif(not WINDOWS, reason="junction 是 Windows 语义")
def test_f3_junction_rejected_on_write_path_too(tmp_path):
    root = _space(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    if not _junction(root / "link", outside):
        pytest.skip("无法创建 junction")
    assert _code_of(lambda: P.resolve_inside(str(root), "link/x.txt", writing=True)) == P.E_PATH_ESCAPE


@pytest.mark.skipif(not WINDOWS, reason="junction 是 Windows 语义")
def test_f4_junction_inside_root_allowed_with_warning(tmp_path):
    root = _space(tmp_path)
    inner = root / "inner"
    inner.mkdir()
    fsfix.write_text(inner, "b.txt", "b")
    if not _junction(root / "jinside", inner):
        pytest.skip("无法创建 junction")
    guarded = P.resolve_inside(str(root), "jinside/b.txt")
    assert guarded.warnings == ("internal-reparse:jinside",)
    assert guarded.relative == "jinside/b.txt"


@pytest.mark.skipif(not WINDOWS, reason="junction 是 Windows 语义")
def test_f4_junction_detected_by_reparse_tag_not_islink(tmp_path):
    """实测：junction 的 `os.path.islink` 是 False，只有 reparse 位能看见它。"""

    root = _space(tmp_path)
    inner = root / "inner"
    inner.mkdir()
    if not _junction(root / "j", inner):
        pytest.skip("无法创建 junction")
    assert os.path.islink(root / "j") is False
    assert P.reparse_tag(str(root / "j")) == P.REPARSE_TAG_MOUNT_POINT


@pytest.mark.skipif(not WINDOWS, reason="junction 是 Windows 语义")
def test_f6_dangling_junction_reports_missing_not_escape(tmp_path):
    root = _space(tmp_path)
    target = tmp_path / "nowhere"
    if not _junction(root / "dang", target):
        pytest.skip("无法创建 junction")
    if os.path.exists(root / "dang"):  # pragma: no cover - 目标已存在则不是悬空
        pytest.skip("目标目录意外存在")
    assert _code_of(lambda: P.resolve_inside(str(root), "dang/x.txt")) == P.E_PATH_MISSING


# ---------------------------------------------------------------------------
# F5：symlink
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not WINDOWS, reason="用例针对 Windows symlink 语义")
def test_f5_symlink_escaping_root_rejected(tmp_path):
    root = _space(tmp_path)
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"secret")
    if not _symlink(root / "sym.bin", outside):
        pytest.skip("本机不允许创建 symlink")
    assert _code_of(lambda: P.resolve_inside(str(root), "sym.bin")) == P.E_PATH_ESCAPE


def test_reparse_tag_of_plain_file_is_zero(tmp_path):
    root = _space(tmp_path)
    fsfix.write_text(root, "a.txt", "x")
    assert P.reparse_tag(str(root / "a.txt")) == 0


# ---------------------------------------------------------------------------
# F7/F8：硬链接（读放行 + 告警；写拒绝）
# ---------------------------------------------------------------------------


def _hardlink_pair(tmp_path):
    root = _space(tmp_path)
    outside = tmp_path / "shared.bin"
    outside.write_bytes(b"data")
    if not hasattr(os, "link"):
        pytest.skip("平台不支持硬链接")
    try:
        os.link(str(outside), str(root / "hard.bin"))
    except OSError:
        pytest.skip("无法创建硬链接")
    return root, outside


def test_f7_hardlink_read_allowed_with_warning(tmp_path):
    root, _ = _hardlink_pair(tmp_path)
    guarded = P.resolve_inside(str(root), "hard.bin")
    assert guarded.warnings == ("hardlink:hard.bin",)
    payload = P.read_guarded(str(root), "hard.bin")
    assert payload.data == b"data"


def test_f8_hardlink_write_rejected(tmp_path):
    root, _ = _hardlink_pair(tmp_path)
    assert _code_of(lambda: P.resolve_inside(str(root), "hard.bin", writing=True)) == P.E_HARDLINK_TARGET


def test_f8_hardlink_nlink_is_visible(tmp_path):
    """硬链接的判据是 `st_nlink > 1`（同一物理文件的合法别名——所以读路径只告警）。"""

    root, outside = _hardlink_pair(tmp_path)
    assert os.stat(root / "hard.bin").st_nlink > 1
    assert os.path.samefile(str(outside), str(root / "hard.bin"))


# ---------------------------------------------------------------------------
# F9/F10：长路径与 `\\?\` 前缀
# ---------------------------------------------------------------------------


def test_f9_long_path_read_works_with_prefix(tmp_path):
    root = _space(tmp_path)
    deep, relative = _long_file(root)
    try:
        assert len(deep) > P.PATH_HARD_LIMIT
        guarded = P.resolve_inside(str(root), relative)
        assert guarded.path.startswith("\\\\?\\")
        assert P.read_guarded(str(root), relative).data == b"deep"
    finally:
        fsfix.rmtree_force(root)


def test_f9_long_path_write_works_with_prefix(tmp_path):
    root = _space(tmp_path)
    deep, relative = _long_file(root)
    try:
        P.write_guarded(str(root), relative, b"rewritten")
        assert P.read_guarded(str(root), relative).data == b"rewritten"
    finally:
        fsfix.rmtree_force(root)


def test_f9_old_is_relative_to_guard_misfires_on_long_path(tmp_path):
    """回归锚点：老写法（`resolve()` 后 `is_relative_to`）会把合法长路径判成越界。"""

    import pathlib

    root = _space(tmp_path)
    deep, _relative = _long_file(root)
    try:
        old_result = pathlib.Path(P.to_api_path(deep)).resolve()
        assert str(old_result).startswith("\\\\?\\")  # resolve() 保留前缀（实测）
        assert not old_result.is_relative_to(pathlib.Path(os.path.abspath(str(root))).resolve())
    finally:
        fsfix.rmtree_force(root)


def test_f10_prefixed_root_is_normalized(tmp_path):
    root = _space(tmp_path)
    fsfix.write_text(root, "a.txt", "x")
    guarded = P.resolve_inside("\\\\?\\" + os.path.abspath(str(root)), "a.txt")
    assert guarded.relative == "a.txt"


def test_f10_relative_of_strips_prefix(tmp_path):
    root = _space(tmp_path)
    fsfix.write_text(root, "a.txt", "x")
    prefixed = "\\\\?\\" + os.path.abspath(str(root / "a.txt"))
    assert P.relative_of(str(root), prefixed) == "a.txt"


def test_strip_long_prefix_handles_unc():
    assert P.strip_long_prefix("\\\\?\\C:\\a\\b") == "C:\\a\\b"
    assert P.strip_long_prefix("\\\\?\\UNC\\server\\share\\x") == "\\\\server\\share\\x"
    assert P.strip_long_prefix("C:\\a") == "C:\\a"


# ---------------------------------------------------------------------------
# F11/F13：大小写与 Unicode 归一化
# ---------------------------------------------------------------------------


def test_f11_case_collision_detected():
    assert P.case_collisions(["Case.txt", "case.txt", "a.txt"]) == (("Case.txt", "case.txt"),)


def test_f11_case_collision_on_windows_means_silent_overwrite(tmp_path):
    """真机证据：同目录写 `Case.txt` 再写 `case.txt` 只剩一个文件。"""

    root = _space(tmp_path)
    fsfix.write_text(root, "Case.txt", "1")
    fsfix.write_text(root, "case.txt", "2")
    names = sorted(os.listdir(root))
    assert len(names) == 1
    assert P.case_collisions(names) == ()


def test_f11_casefold_is_stricter_than_lower():
    assert P.case_key("straße") == P.case_key("STRASSE")
    assert P.case_key("İstanbul") != P.case_key("istanbul")


def test_f13_nfc_nfd_conflict_detected():
    groups = P.normal_form_conflicts(["caf\u00e9.txt", "cafe\u0301.txt"])
    assert len(groups) == 1
    assert not P.is_nfc("cafe\u0301.txt")
    assert P.is_nfc("caf\u00e9.txt")


def test_f13_nfc_nfd_coexist_on_ntfs(tmp_path):
    """NTFS 不归一化：NFC 与 NFD 是两个文件（跨平台告警的来源）。"""

    root = _space(tmp_path)
    fsfix.write_text(root, "caf\u00e9.txt", "nfc")
    fsfix.write_text(root, "cafe\u0301.txt", "nfd")
    names = os.listdir(root)
    assert len(names) == 2
    assert P.normal_form_conflicts(names)


# ---------------------------------------------------------------------------
# F12：保留名 / 尾点 / 尾空格 / 非法字符
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    ["nul", "NUL", "nul.txt", "con.json", "aux.txt", "com1.json", "page.", "page ", "a:b.json", "q?.json", "star*.json"],
)
def test_f12_reserved_and_illegal_names_rejected(tmp_path, name):
    root = _space(tmp_path)
    assert _code_of(lambda: P.resolve_inside(str(root), name, writing=True, may_be_missing=True)) == (
        P.E_PATH_INVALID
    )


def test_f12_control_characters_rejected(tmp_path):
    root = _space(tmp_path)
    assert _code_of(lambda: P.resolve_inside(str(root), "a\x01b", writing=True, may_be_missing=True)) == (
        P.E_PATH_INVALID
    )


def test_f12_empty_and_long_segments(tmp_path):
    root = _space(tmp_path)
    assert _code_of(lambda: P.logical_parts("")) == P.E_PATH_INVALID
    assert _code_of(lambda: P.logical_parts("x" * 81)) == P.E_PATH_INVALID


# ---------------------------------------------------------------------------
# F14/F15：暂存与发布
# ---------------------------------------------------------------------------


def test_f14_stage_in_target_directory_publishes_without_residue(tmp_path):
    root = _space(tmp_path)
    target = str(root / "a.txt")
    P.atomic_write(target, b"one")
    P.atomic_write(target, b"two")
    assert (root / "a.txt").read_bytes() == b"two"
    assert [name for name in os.listdir(root) if name.startswith(".stage-")] == []


def test_f14_publish_is_replacement_not_in_place(tmp_path):
    """发布走 `os.replace`：换的是目录项。硬链接证人仍读到旧字节 = 旧 inode 没被原地改写。"""

    root = _space(tmp_path)
    target = root / "a.txt"
    target.write_bytes(b"old")
    witness = root / "witness.bin"
    try:
        os.link(str(target), str(witness))
    except OSError:
        pytest.skip("本机无法创建硬链接，无法做「原地写 vs 换目录项」判别")
    P.atomic_write(str(target), b"new")
    assert target.read_bytes() == b"new"
    assert witness.read_bytes() == b"old"


def test_f15_cross_volume_publish_rejected(tmp_path):
    """暂存在 C:、目标在 F:（或反之）：必须报 E_CROSS_VOLUME，不得只抛原始 OSError。"""

    import tempfile

    staging_source = tmp_path / "staged.bin"
    staging_source.write_bytes(b"x")
    foreign = os.path.join(os.getcwd(), "should-never-exist.bin")
    if P.same_volume(str(staging_source), foreign):
        pytest.skip("本机 tmp 与仓库同卷，无法构造跨卷场景")
    assert _code_of(lambda: P.publish_staged(str(staging_source), foreign)) == P.E_CROSS_VOLUME
    assert not os.path.exists(foreign)
    assert staging_source.exists()  # 拒绝发生在任何写入之前


def test_f15_same_volume_is_detected(tmp_path):
    root = _space(tmp_path)
    assert P.same_volume(str(root), str(root / "a.txt")) is True
    assert P._same_volume(str(root), str(tmp_path)) is True


# ---------------------------------------------------------------------------
# F16：TOCTOU（打开前后身份复核）
# ---------------------------------------------------------------------------


def test_f16_identity_change_between_check_and_open_detected(tmp_path, monkeypatch):
    root = _space(tmp_path)
    fsfix.write_text(root, "a.txt", "x")
    real = os.stat(str(root / "a.txt"), follow_symlinks=False)
    forged = os.stat_result(
        (stat_module.S_IFREG | 0o644, real.st_ino + 1, real.st_dev, 1, 0, 0, real.st_size, 0, 0, 0)
    )
    monkeypatch.setattr(P, "_STAT", lambda *_args, **_kwargs: forged)
    assert _code_of(lambda: P.read_guarded(str(root), "a.txt")) == P.E_PATH_CHANGED


def test_f16_unchanged_identity_reads_through_verified_handle(tmp_path):
    root = _space(tmp_path)
    fsfix.write_text(root, "a.txt", "payload")
    assert P.read_guarded(str(root), "a.txt").data == b"payload"


def test_f16_max_bytes_limit(tmp_path):
    root = _space(tmp_path)
    fsfix.write_text(root, "a.txt", "0123456789")
    assert _code_of(lambda: P.read_guarded(str(root), "a.txt", max_bytes=3)) == P.E_PATH_INVALID


# ---------------------------------------------------------------------------
# F17：云占位
# ---------------------------------------------------------------------------


def test_f17_cloud_placeholder_bit_detection():
    forged = os.stat_result((stat_module.S_IFREG, 1, 1, 1, 0, 0, 10, 0, 0, 0))
    assert P.is_cloud_placeholder(forged) is False


def test_f17_cloud_placeholder_rejected_on_read(tmp_path, monkeypatch):
    root = _space(tmp_path)
    fsfix.write_text(root, "a.txt", "x")
    real = os.stat(str(root / "a.txt"), follow_symlinks=False)

    class _Forged:
        """只伪造 `st_file_attributes`，其余属性透传（不假装能读到内容）。"""

        def __init__(self, inner):
            self._inner = inner
            self.st_file_attributes = P.FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS
            for attribute in dir(inner):
                if attribute.startswith("st_") and attribute != "st_file_attributes":
                    object.__setattr__(self, attribute, getattr(inner, attribute))

    monkeypatch.setattr(P, "_STAT", lambda *_args, **_kwargs: _Forged(real))
    assert _code_of(lambda: P.read_guarded(str(root), "a.txt")) == P.E_OFFLINE_PLACEHOLDER


# ---------------------------------------------------------------------------
# F18：不抄 POSIX（不 fsync 目录）
# ---------------------------------------------------------------------------


def test_f18_no_directory_fsync_in_implementation():
    source = (P.__file__ and open(P.__file__, encoding="utf-8").read()) or ""
    assert "O_DIRECTORY" not in source
    assert "fsync(" in source  # 只 fsync 文件句柄
    fsync_lines = [line for line in source.splitlines() if "fsync(" in line and not line.strip().startswith("#")]
    # 追加了 `append_bytes`：它 fsync 的是**已打开的文件 fd**（`os.fsync(fd)`），
    # 与 `handle.fileno()` 同类；被禁的是「对目录 fsync」，这条断言继续守住它。
    assert all(
        ("handle.fileno()" in line) or ("os.fsync(fd)" in line)
        for line in fsync_lines
        if "os.fsync" in line
    )
    assert "fsync(os.open" not in source


# ---------------------------------------------------------------------------
# 辅助原语
# ---------------------------------------------------------------------------


def test_missing_path_reports_missing(tmp_path):
    root = _space(tmp_path)
    assert _code_of(lambda: P.resolve_inside(str(root), "nope.txt")) == P.E_PATH_MISSING


def test_missing_root_reports_missing(tmp_path):
    assert _code_of(lambda: P.resolve_inside(str(tmp_path / "gone"), "a.txt")) == P.E_PATH_MISSING


def test_directory_where_file_expected_rejected(tmp_path):
    root = _space(tmp_path)
    (root / "d").mkdir()
    assert _code_of(lambda: P.resolve_inside(str(root), "d")) == P.E_PATH_INVALID


def test_expect_dir_honours_type(tmp_path):
    root = _space(tmp_path)
    (root / "d").mkdir()
    assert P.resolve_inside(str(root), "d", expect="dir").relative == "d"
    assert _code_of(lambda: P.resolve_inside(str(root), "d", expect="file")) == P.E_PATH_INVALID


def test_may_be_missing_allows_new_leaf(tmp_path):
    root = _space(tmp_path)
    guarded = P.resolve_inside(str(root), "new.txt", may_be_missing=True)
    assert guarded.is_missing and guarded.relative == "new.txt"


def test_missing_intermediate_component_rejected_on_read(tmp_path):
    root = _space(tmp_path)
    assert _code_of(lambda: P.resolve_inside(str(root), "no/dir/a.txt")) == P.E_PATH_MISSING


def test_write_path_may_create_missing_tail_directories(tmp_path):
    """写路径允许缺尾（`init_space` 要建 `.wiki/`）：名字仍逐段过 logical_parts。"""

    root = _space(tmp_path)
    P.write_guarded(str(root), ".wiki/space.json", b"{}")
    assert (root / ".wiki" / "space.json").read_bytes() == b"{}"


def test_write_path_still_rejects_illegal_tail_component(tmp_path):
    root = _space(tmp_path)
    assert _code_of(
        lambda: P.resolve_inside(str(root), "new-dir/nul", writing=True, may_be_missing=True)
    ) == P.E_PATH_INVALID


def test_inside_wrapper_parameter_order(tmp_path):
    root = _space(tmp_path)
    fsfix.write_text(root, "a.txt", "x")
    assert P._inside("a.txt", str(root)).relative == "a.txt"
    assert _code_of(lambda: P._inside("../x", str(root))) == P.E_PATH_INVALID


def test_guarded_path_carries_no_identity(tmp_path):
    """物理路径不是 ID：`GuardedPath` 只有路径/相对路径/告警，没有任何 id 字段。"""

    fields = set(P.GuardedPath.__dataclass_fields__)
    assert fields == {"path", "relative", "warnings", "real", "stat"}


# ---------------------------------------------------------------------------
# slug 规则（契约 §4.1）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("slug", ["a", "abc", "a-b", "a1-b2", "page-2"])
def test_slug_accepts_ascii_lowercase(slug):
    assert P.check_slug(slug) == slug


@pytest.mark.parametrize("slug", ["A", "a_b", "a.b", "-a", "a-", "a--b", "中文", "a b", ""])
def test_slug_rejects_nonconforming(slug):
    assert _code_of(lambda: P.check_slug(slug)) in (P.E_SLUG_INVALID, P.E_PATH_INVALID)


@pytest.mark.parametrize("slug", ["__files__", "__cache__", "__temp__", ".wiki"])
def test_slug_reserved_names_rejected(slug):
    assert _code_of(lambda: P.check_slug(slug)) == P.E_SLUG_INVALID


def test_slugify_title_is_ascii_and_stable():
    assert P.slugify_title("Hello World 1.2") == "hello-world-1-2"
    assert P.slugify_title("中文标题") == ""
    assert P.fallback_slug("page_abc").startswith("page-")


def test_unique_slug_appends_suffix():
    assert P.unique_slug("alpha", ["alpha"]) == "alpha-2"
    assert P.unique_slug("alpha", ["ALPHA"]) == "alpha-2"
    assert P.unique_slug("alpha", []) == "alpha"


def test_join_and_split_relative():
    assert P.join_relative("a", "", "b") == "a/b"
    assert P.split_relative("a/b") == ("a", "b")
    assert P.split_relative("") == ()
