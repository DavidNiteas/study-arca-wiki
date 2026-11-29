"""P1.1 最小 CLI 骨架：version + capabilities（forge 协议接线演示）。

P1.6 批重写为全量命令面；本文件立 typer + forge 封装的标准接线形态：
命令 = @app.command + @receipt_command，返回 (status, result) 元组；
main = run_app(app, argv, prog_name="aw")。
"""

import typer

from arca_forge.protocol import RECEIPT_SCHEMA
from arca_forge.typer_ext import receipt_command, run_app

from arca_wiki import PROTOCOL_VERSION, TOOL_ID, __version__

app = typer.Typer(
    add_completion=False,
    no_args_is_help=False,
    help="arca-wiki CLI（P1.1 骨架：version + capabilities）",
)


@app.command("version")
@receipt_command("version")
def version() -> tuple[str, dict]:
    """工具版本信息。"""
    return "ok", {"tool": TOOL_ID, "version": __version__}


@app.command("capabilities")
@receipt_command("capabilities")
def capabilities() -> tuple[str, dict]:
    """能力声明（forge 协议握手入口）。"""
    return "ok", {
        "tool": TOOL_ID,
        "version": __version__,
        "protocol_version": PROTOCOL_VERSION,
        "receipt_schema": RECEIPT_SCHEMA,
        "modules": {
            "core": "implemented (P1.2)",
            "adapters.filesystem": "implemented (P1.3)",
            "store": "implemented (P1.4)",
            "snapshot": "implemented (P1.5)",
        },
    }


def main(argv: list[str] | None = None) -> int:
    # 回执 envelope 的 tool 必须标识被调用工具：显式传本库 TOOL_ID，
    # 不得沿用 forge 封装层缺省的 study-arca-forge（跨成员协议缺陷修正，P1.1）。
    return run_app(app, argv, prog_name="aw", tool_id=TOOL_ID)


if __name__ == "__main__":
    raise SystemExit(main())
