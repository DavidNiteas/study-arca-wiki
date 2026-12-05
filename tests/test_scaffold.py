"""P1.1 骨架冒烟：回执 envelope 的 tool 身份必须是被调用工具（arca-wiki），而非 forge。

历史缺陷：forge 封装层在回执构造处硬编码自身 TOOL_ID，导致 wiki 命令回执报
``study-arca-forge``。本批修正后，wiki 的 main 显式传 ``tool_id=TOOL_ID``。
"""

import json

from arca_wiki.cli import main


def _receipt(capsys) -> dict:
    """stdout 必须恰一行 JSON 回执；返回其解析结果。"""

    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert len(lines) == 1, f"stdout 应只有一行回执，实际 {len(lines)} 行：{lines!r}"
    return json.loads(lines[0])


def test_version_receipt_identifies_arca_wiki(capsys):
    assert main(["version"]) == 0

    payload = _receipt(capsys)
    assert payload["schema"] == "forge.cli-receipt/1"
    assert payload["tool"] == "study-arca-wiki"
    assert payload["command"] == "version"
    assert payload["status"] == "ok"
    assert payload["result"]["version"] == "1.0.6"


def test_capabilities_receipt_tool_and_schema(capsys):
    assert main(["capabilities"]) == 0

    payload = _receipt(capsys)
    assert payload["tool"] == "study-arca-wiki"
    assert payload["status"] == "ok"
    assert payload["protocol_version"] == "1"
    assert payload["result"]["receipt_schema"] == "forge.cli-receipt/1"


def test_usage_error_receipt_also_identifies_arca_wiki(capsys):
    assert main(["no-such-command"]) == 3

    payload = _receipt(capsys)
    assert payload["tool"] == "study-arca-wiki"
    assert payload["status"] == "rejected"
    assert payload["error"]["code"] == "usage_error"
