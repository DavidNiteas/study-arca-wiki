"""P1.8 构建期防漂移：渲染产物 = 模板 × 命令面（改任一，摘要必变）。

钉三件事：

1. **戳齐全**：文案里 `tool` / `tool_version` / `protocol_version` / `commands_sha256`
   四项都来自现场值，不是手写；
2. **命令表与命令面同源**：表里每行都对应一个真实 leaf 命令（数量逐一相等）；
3. **生成物等于现场渲染**：改了模板或命令面忘了重新渲染 → 本文件立刻红
   （「模板漂移检测」）。
"""

from __future__ import annotations

import re

import pytest
import typer
from arca_forge.protocol import ForgeError
from arca_wiki import PROTOCOL_VERSION, TOOL_ID, __version__
from arca_wiki import skillpack
from arca_wiki.cli import app


def _rendered() -> str:
    return skillpack.render_skill(app)


def _dummy_app(*, extra: bool = False, param: bool = False, reverse: bool = False) -> typer.Typer:
    """合成命令树：用于证明摘要确实跟着命令面走（不依赖真实 app 的增删）。"""

    application = typer.Typer(add_completion=False)

    def alpha() -> None:
        """α：无参数命令。"""

    def beta(level: str = typer.Option("", "--level", help="级别")) -> None:
        """β：一个选项。"""

    def alpha_with_param(depth: int = typer.Option(0, "--depth", help="深度")) -> None:
        """α：无参数命令。"""

    commands: list[tuple[str, object]] = [
        ("alpha", alpha_with_param if param else alpha),
        ("beta", beta),
    ]
    if extra:

        def gamma() -> None:
            """γ：新增命令。"""

        commands.append(("gamma", gamma))
    if reverse:
        commands.reverse()
    for name, fn in commands:
        application.command(name)(fn)
    return application


def _app_with_alpha(help_text: str) -> typer.Typer:
    """两条命令（保证根是命令组）、单参数；只有帮助文案不同。"""

    application = typer.Typer(add_completion=False)

    def alpha(level: str = typer.Option("", "--level", help="级别")) -> None:
        return None

    def beta() -> None:
        """β。"""

    alpha.__doc__ = help_text
    application.command("alpha")(alpha)
    application.command("beta")(beta)
    return application


# ---------------------------------------------------------------------------
# 戳
# ---------------------------------------------------------------------------


def test_render_carries_all_four_stamps():
    stamps = skillpack.stamps(_rendered())

    assert stamps["tool"] == TOOL_ID
    assert stamps["tool_version"] == __version__
    assert stamps["protocol_version"] == PROTOCOL_VERSION
    assert stamps["commands_sha256"] == skillpack.commands_sha256(app)
    assert re.fullmatch(r"[0-9a-f]{64}", stamps["commands_sha256"] or "")


def test_render_leaves_no_placeholders():
    text = _rendered()

    assert "$tool_version" not in text
    assert "$protocol_version" not in text
    assert "$commands_sha256" not in text
    assert "$command_table" not in text
    assert "$tool_id" not in text
    # 模板里若出现未登记的 `$名字`，渲染会抛错——这里兜住「渲染成功但残留占位」的假绿
    assert "$" not in text


def test_unknown_template_placeholder_fails_loudly(monkeypatch):
    """模板与渲染器不同步必须报错，不能静默留空（空占位会让代理读到残缺 skill）。"""

    monkeypatch.setattr(skillpack, "_read_template", lambda: "# x\n\n$nope\n")

    with pytest.raises(ForgeError) as caught:
        skillpack.render_skill(app)

    assert caught.value.code == "object_corrupt"
    assert caught.value.status == "invalid"


# ---------------------------------------------------------------------------
# 命令表 ≡ 命令面
# ---------------------------------------------------------------------------


def test_command_table_covers_every_leaf_command():
    text = _rendered()
    surface = skillpack.command_surface(app)

    assert len(surface) >= 20, "命令面数量异常（P1.6 已有 19 条 + skill 三条）"
    for row in surface:
        assert f"`aw {row['name']}`" in text, row["name"]
    rows = [line for line in text.splitlines() if line.startswith("| `aw ")]
    assert len(rows) == len(surface)


def test_command_table_shows_params_and_defaults():
    text = _rendered()

    # 位置参数用反引号名、选项用旗标；两者都必须出现在表里
    assert "`--label`: 必需，str" in text
    assert "`directory`: 必需，str" in text
    assert "`--force`: 标志，bool" in text


def test_surface_is_sorted_and_every_row_documented():
    surface = skillpack.command_surface(app)

    names = [row["name"] for row in surface]
    assert names == sorted(names)
    assert all(row["summary"] for row in surface), "每条命令都要有说明（帮助文本就是代理可读面）"
    assert all(row["params"] is not None for row in surface)


# ---------------------------------------------------------------------------
# 摘要与命令面联动（改命令面 → 哈希变）
# ---------------------------------------------------------------------------


def test_surface_digest_changes_when_command_added():
    assert skillpack.commands_sha256(_dummy_app()) != skillpack.commands_sha256(
        _dummy_app(extra=True)
    )


def test_surface_digest_changes_when_param_changes():
    assert skillpack.commands_sha256(_dummy_app()) != skillpack.commands_sha256(
        _dummy_app(param=True)
    )


def test_surface_digest_changes_when_help_changes():
    """帮助文案属命令面：改了说明而 skill 未重渲染，`verify` 要能报 skill_outdated。"""

    assert skillpack.commands_sha256(
        _app_with_alpha("α：原说明。")
    ) != skillpack.commands_sha256(_app_with_alpha("α：改写后的说明。"))


def test_surface_digest_is_order_insensitive():
    """命令注册顺序变（typer 字典序不同）不影响摘要——摘要只认集合内容。"""

    assert skillpack.commands_sha256(_dummy_app()) == skillpack.commands_sha256(
        _dummy_app(reverse=True)
    )


def test_surface_digest_is_stable_across_calls():
    assert skillpack.commands_sha256(app) == skillpack.commands_sha256(app)


# ---------------------------------------------------------------------------
# 生成物新鲜度（模板漂移检测）
# ---------------------------------------------------------------------------


def test_packaged_artifact_equals_fresh_render():
    """生成物必须是现场渲染：改了模板 / 命令面而忘了 `aw skill render --out` → 红。"""

    entries = dict(skillpack.render_entries(app))
    packaged = dict(skillpack.packaged_entries())

    assert packaged, "包内缺 resources/skills/arca-wiki/SKILL.md"
    assert packaged["SKILL.md"].decode("utf-8") == entries["SKILL.md"].decode("utf-8")


def test_packaged_artifact_is_lf_only():
    """跨平台纪律：生成物不得含 CRLF（Windows 默认换行会让字节与哈希漂移）。"""

    entries = dict(skillpack.packaged_entries())

    assert b"\r\n" not in entries["SKILL.md"]


def test_render_report_is_fresh_in_repo():
    report = skillpack.render_report(app)

    assert report["fresh"] is True
    assert report["packaged_present"] is True
    assert report["stale"] == {"missing": [], "extra": [], "hash_mismatch": []}


def test_render_report_flags_packaged_drift():
    report = skillpack.render_report(app, packaged=[("SKILL.md", b"# stale\n")])

    assert report["fresh"] is False
    assert report["stale"]["hash_mismatch"] == ["SKILL.md"]


def test_render_report_flags_missing_packaged_artifact():
    report = skillpack.render_report(app, packaged=[])

    assert report["fresh"] is False
    assert report["packaged_present"] is False
    assert report["stale"]["missing"] == ["SKILL.md"]
