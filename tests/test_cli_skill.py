"""P1.8 CLI 层行为：`aw skill render / inject / verify` 的回执、退出码与刷新语义。

沿用 `test_cli.py` 的惯法：回执必须**恰一行 JSON**；用法错误经 `main()` 走协议退出码 3。
"""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path

from arca_forge import skills as forge_skills
from arca_wiki import skillpack
from arca_wiki.cli import app, main


def _receipt(stdout: str) -> dict:
    lines = [line for line in stdout.splitlines() if line.strip()]
    assert len(lines) == 1, f"stdout 应只有一行回执，实际 {len(lines)} 行：{lines!r}"
    return json.loads(lines[0])


def _run(*args: str) -> tuple[int, dict]:
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = main(list(args))
    return code, _receipt(buffer.getvalue())


# ---------------------------------------------------------------------------
# render
# ---------------------------------------------------------------------------


def test_skill_render_reports_fresh_package():
    code, receipt = _run("skill", "render")

    assert code == 0
    assert receipt["command"] == "skill render"
    assert receipt["status"] == "ok"
    result = receipt["result"]
    assert result["skill_name"] == "arca-wiki"
    assert result["fresh"] is True
    assert result["packaged_present"] is True
    assert result["commands_sha256"] == skillpack.commands_sha256(app)


def test_skill_render_check_passes_on_clean_tree():
    code, receipt = _run("skill", "render", "--check")

    assert code == 0
    assert receipt["status"] == "ok"
    assert receipt["result"]["fresh"] is True


def test_skill_render_check_fails_when_package_stale(monkeypatch):
    monkeypatch.setattr(skillpack, "packaged_entries", lambda: [("SKILL.md", b"# stale\n")])

    code, receipt = _run("skill", "render", "--check")

    assert code == 3
    assert receipt["status"] == "invalid"
    assert receipt["error"]["code"] == "operation_conflict"
    assert receipt["error"]["details"]["detail_code"] == "render_stale"


def test_skill_render_out_writes_artifact(tmp_path):
    code, receipt = _run("skill", "render", "--out", str(tmp_path))

    assert code == 0
    assert receipt["status"] == "committed"
    written = tmp_path / "arca-wiki" / "SKILL.md"
    assert written.is_file()
    assert receipt["result"]["changed"] is True
    assert receipt["result"]["content_sha256"] == forge_skills.content_sha256_of(
        [("SKILL.md", written.read_bytes())]
    )


def test_skill_render_out_twice_reports_unchanged(tmp_path):
    _run("skill", "render", "--out", str(tmp_path))

    code, receipt = _run("skill", "render", "--out", str(tmp_path))

    assert code == 0
    assert receipt["result"]["changed"] is False


def test_skill_render_out_and_check_are_mutually_exclusive(tmp_path):
    code, receipt = _run("skill", "render", "--out", str(tmp_path), "--check")

    assert code == 3
    assert receipt["status"] == "rejected"
    assert receipt["error"]["code"] == "usage_error"
    assert not (tmp_path / "arca-wiki").exists()


def test_skill_render_out_matches_packaged_bytes(tmp_path):
    """生成命令写出来的字节必须与包内已提交产物一致（构建入口 == 仓库现状）。"""

    _run("skill", "render", "--out", str(tmp_path))

    written = (tmp_path / "arca-wiki" / "SKILL.md").read_bytes()
    packaged = dict(skillpack.packaged_entries())["SKILL.md"]
    assert written == packaged


# ---------------------------------------------------------------------------
# inject / verify
# ---------------------------------------------------------------------------


def test_skill_inject_then_verify_through_cli(tmp_path):
    code, injected = _run("skill", "inject", "--target", str(tmp_path))
    assert code == 0
    assert injected["status"] == "committed"
    assert injected["result"]["layout"] is None
    assert (tmp_path / "arca-wiki" / "SKILL.md").is_file()

    code, verified = _run("skill", "verify", "--target", str(tmp_path))
    assert code == 0
    assert verified["status"] == "ok"
    assert verified["result"]["checks"] == {
        "content": "match",
        "protocol": "match",
        "commands": "match",
        "render": "match",
    }


def test_skill_inject_rejects_second_run(tmp_path):
    _run("skill", "inject", "--target", str(tmp_path))

    code, receipt = _run("skill", "inject", "--target", str(tmp_path))

    assert code == 1
    assert receipt["status"] == "rejected"
    assert receipt["error"]["code"] == "target_not_empty"


def test_skill_inject_force_through_cli(tmp_path):
    _run("skill", "inject", "--target", str(tmp_path))

    code, receipt = _run("skill", "inject", "--target", str(tmp_path), "--force")

    assert code == 0
    assert receipt["status"] == "committed"
    assert receipt["result"]["overwritten"] is True


def test_skill_verify_detects_tamper_exit_4(tmp_path):
    _run("skill", "inject", "--target", str(tmp_path))
    path = tmp_path / "arca-wiki" / "SKILL.md"
    path.write_bytes(path.read_bytes() + b"\n")

    code, receipt = _run("skill", "verify", "--target", str(tmp_path))

    assert code == 4
    assert receipt["status"] == "invalid"
    assert receipt["error"]["code"] == "object_corrupt"
    assert receipt["error"]["details"]["detail_code"] == "content_sha256_mismatch"


def test_skill_verify_missing_target_is_invalid(tmp_path):
    code, receipt = _run("skill", "verify", "--target", str(tmp_path / "absent"))

    assert receipt["status"] == "invalid"
    assert receipt["error"]["code"] == "file_not_found"
    assert code == 4


def test_skill_inject_defaults_to_project_layout(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    code, receipt = _run("skill", "inject")

    assert code == 0
    assert receipt["result"]["layout"] == "project"
    assert (tmp_path / ".agents" / "skills" / "arca-wiki" / "SKILL.md").is_file()


# ---------------------------------------------------------------------------
# capabilities 投影（命令面单一事实源的第三处消费）
# ---------------------------------------------------------------------------


def test_capabilities_lists_skill_commands_and_module():
    code, receipt = _run("capabilities")

    assert code == 0
    result = receipt["result"]
    assert result["modules"]["skill"] == "implemented (P1.8)"
    assert {"skill render", "skill inject", "skill verify"} <= set(result["commands"])


def test_capabilities_command_list_matches_walked_surface():
    """`commands` 是手写清单 → 必须与 typer 命令树逐一相等（否则就是第二份真相）。"""

    _, receipt = _run("capabilities")
    declared = set(receipt["result"]["commands"]) | {"version", "capabilities"}
    walked = {row["name"] for row in skillpack.command_surface(app)}

    assert declared == walked


# ---------------------------------------------------------------------------
# 边界：注入目标不许被当成 Space 误伤
# ---------------------------------------------------------------------------


def test_skill_inject_does_not_create_space_layout(tmp_path):
    _run("skill", "inject", "--target", str(tmp_path))

    assert not (tmp_path / ".wiki").exists()
    assert sorted(item.name for item in Path(tmp_path).iterdir()) == ["arca-wiki"]
