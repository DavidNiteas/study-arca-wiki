"""P1.8 运行期防漂移：capabilities 握手 + 协议失配必须「停手」。

分工：

* `aw capabilities` 是**运行期**唯一握手面（`protocol_version` + `skill.commands_sha256`）；
* skill 文案里的 §0 戳表是构建期固化的期望值；
* 两者不等 → `verify` 报 `protocol_mismatch`（停手）/ `skill_outdated`（重注入）。

本文件的负例都**绕开内容哈希**（改戳后同步刷新元数据），从而证明协议/命令面比对
是独立的一道防线，不是 content_sha256 的副产物。
"""

from __future__ import annotations

import contextlib
import io
import json
import re
from pathlib import Path

from arca_forge import skills as forge_skills
from arca_wiki import PROTOCOL_VERSION, skillpack
from arca_wiki.cli import app, main

SKILL_DIR = skillpack.SKILL_NAME


def _run(*args: str) -> tuple[int, dict]:
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = main(list(args))
    lines = [line for line in buffer.getvalue().splitlines() if line.strip()]
    assert len(lines) == 1, f"stdout 应只有一行回执：{lines!r}"
    return code, json.loads(lines[0])


def _skill_path(target, name: str = "SKILL.md") -> Path:
    return Path(target) / SKILL_DIR / name


def _refresh_metadata_hash(target) -> None:
    """把元数据里的 content_sha256 与新内容对齐（模拟「注入方自己写错戳」而非文件被改）。"""

    path = _skill_path(target, forge_skills.SKILL_META_FILENAME)
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["content_sha256"] = forge_skills.content_sha256_of(
        forge_skills.collect_target_entries(target, SKILL_DIR)
    )
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")


def _rewrite_stamp(target, key: str, value: str) -> None:
    md = _skill_path(target)
    text = md.read_text(encoding="utf-8")
    pattern = rf"^(\|\s*{key}\s*\|\s*`)[^`]*(`\s*\|)$"
    replaced, count = re.subn(pattern, rf"\g<1>{value}\g<2>", text, flags=re.MULTILINE)
    assert count == 1, f"戳表里应有且只有一个 {key} 行"
    md.write_bytes(replaced.encode("utf-8"))
    _refresh_metadata_hash(target)


# ---------------------------------------------------------------------------
# 握手面
# ---------------------------------------------------------------------------


def test_capabilities_protocol_version_matches_skill_stamp():
    code, receipt = _run("capabilities")

    assert code == 0
    result = receipt["result"]
    packaged = dict(skillpack.packaged_entries())["SKILL.md"].decode("utf-8")
    stamps = skillpack.stamps(packaged)

    assert result["protocol_version"] == PROTOCOL_VERSION
    assert stamps["protocol_version"] == result["protocol_version"]


def test_capabilities_skill_block_is_live_surface():
    code, receipt = _run("capabilities")

    assert code == 0
    block = receipt["result"]["skill"]
    assert block["name"] == SKILL_DIR
    assert block["commands_sha256"] == skillpack.commands_sha256(app)
    assert set(block["layouts"]) == {"project", "user"}


def test_packaged_skill_commands_stamp_matches_live_surface():
    """今天这一步必须过：包内 skill 是当前命令面的投影（运行期握手即 done）。"""

    packaged = dict(skillpack.packaged_entries())["SKILL.md"].decode("utf-8")

    assert skillpack.stamps(packaged)["commands_sha256"] == skillpack.commands_sha256(app)


def test_skill_doc_keeps_stop_rule():
    """接手协议文本可读性守卫：删掉「停手」规则 → 这里红（文案是防漂移的一部分）。"""

    text = dict(skillpack.packaged_entries())["SKILL.md"].decode("utf-8")

    assert "aw capabilities" in text
    assert "停手" in text
    assert "aw skill inject --force" in text
    assert "commands_sha256" in text


# ---------------------------------------------------------------------------
# 负例：协议失配 → 停手
# ---------------------------------------------------------------------------


def test_protocol_mismatch_is_invalid_and_says_stop(tmp_path):
    skillpack.inject(str(tmp_path), app)
    _rewrite_stamp(tmp_path, "protocol_version", "9")

    result = skillpack.verify(tmp_path, app)

    assert result.status == "invalid"
    assert result.error["code"] == "protocol_unsupported"
    assert result.error["details"]["detail_code"] == "protocol_mismatch"
    assert result.error["details"]["skill_protocol_version"] == "9"
    assert result.error["details"]["tool_protocol_version"] == PROTOCOL_VERSION
    assert "停手" in result.error["message"]
    # 内容哈希这一项仍然是 match：协议判定独立于 content_sha256
    assert result.result["checks"]["content"] == "match"
    assert result.result["checks"]["protocol"] == "mismatch"


def test_protocol_mismatch_wins_over_other_findings(tmp_path):
    """最可操作的结论先报：协议失配连命令面过期都不必看。"""

    skillpack.inject(str(tmp_path), app)
    _rewrite_stamp(tmp_path, "protocol_version", "2")
    _rewrite_stamp(tmp_path, "commands_sha256", "0" * 64)

    result = skillpack.verify(tmp_path, app)

    assert result.error["code"] == "protocol_unsupported"
    assert result.error["details"]["detail_code"] == "protocol_mismatch"


# ---------------------------------------------------------------------------
# 负例：命令面 / 模板过期 → skill_outdated
# ---------------------------------------------------------------------------


def test_outdated_commands_stamp_reports_skill_outdated(tmp_path):
    skillpack.inject(str(tmp_path), app)
    _rewrite_stamp(tmp_path, "commands_sha256", "0" * 64)

    result = skillpack.verify(tmp_path, app)

    assert result.status == "invalid"
    assert result.error["code"] == "operation_conflict"
    assert result.error["details"]["detail_code"] == "skill_outdated"
    assert result.error["details"]["tool_commands_sha256"] == skillpack.commands_sha256(app)
    assert result.result["checks"]["commands"] == "outdated"
    assert result.result["checks"]["content"] == "match"


def test_template_only_drift_reports_skill_outdated(tmp_path):
    """戳没变、只有文案被改（模板改了/手改）→ 渲染比对照样抓得到。"""

    skillpack.inject(str(tmp_path), app)
    md = _skill_path(tmp_path)
    md.write_bytes(md.read_bytes() + "\n多出来的一段话。\n".encode("utf-8"))
    _refresh_metadata_hash(tmp_path)

    result = skillpack.verify(tmp_path, app)

    assert result.status == "invalid"
    assert result.error["details"]["detail_code"] == "skill_outdated"
    assert result.result["checks"]["content"] == "match"
    assert result.result["checks"]["commands"] == "match"
    assert result.result["checks"]["render"] == "stale"


def test_outdated_skill_exit_code_is_call_error(tmp_path):
    """过期 = 调用方该重注入（退出码 3 档），不是数据损坏（4）。"""

    skillpack.inject(str(tmp_path), app)
    _rewrite_stamp(tmp_path, "commands_sha256", "0" * 64)

    code, receipt = _run("skill", "verify", "--target", str(tmp_path))

    assert code == 3
    assert receipt["status"] == "invalid"
    assert receipt["error"]["details"]["detail_code"] == "skill_outdated"
