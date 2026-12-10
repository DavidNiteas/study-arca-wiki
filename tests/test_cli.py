""" CLI 行为测试：回执 schema / 状态词 / 退出码 / 关键路径（命令面全量）。

沿用 forge `tests/test_cli.py` 的惯法：

* 正常路径用 `CliRunner`（回执由 `receipt_command` 产出，退出码即协议码）；
* **用法错误**必须经 `main()` 测（click 默认 2 → 协议 3 的映射发生在 `run_app`）；
* stdout 必须**恰一行 JSON**，人类可读诊断只许走 stderr。

夹具一律用 `fsfix.make_space` 手写磁盘（不让被测写入面自证）。
"""

from __future__ import annotations

import contextlib
import io
import json

import fsfix
from arca_wiki.cli import main


def _receipt(stdout: str) -> dict:
    lines = [line for line in stdout.splitlines() if line.strip()]
    assert len(lines) == 1, f"stdout 应只有一行回执，实际 {len(lines)} 行：{lines!r}"
    return json.loads(lines[0])


def _run(*args: str) -> tuple[int, dict]:
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = main(list(args))
    return code, _receipt(buffer.getvalue())


def _space(tmp_path, name: str = "space"):
    root = tmp_path / name
    fsfix.make_space(root)
    return root


def _init_space(tmp_path, name: str = "cli-space"):
    root = tmp_path / name
    code, receipt = _run("space", "init", str(root), "--name", "space_cli")
    assert code == 0 and receipt["status"] == "committed"
    return root


# ---------------------------------------------------------------------------
# 握手：


def test_capabilities_receipt_lists_command_surface():
    code, receipt = _run("capabilities")

    assert code == 0
    assert receipt["schema"] == "forge.cli-receipt/1"
    assert receipt["tool"] == "study-arca-wiki"
    assert receipt["status"] == "ok"
    result = receipt["result"]
    assert result["receipt_schema"] == "forge.cli-receipt/1"
    assert result["modules"]["cli"] == "implemented"
    assert {"file copy-out", "verify", "skill render"} <= set(result["commands"])
    # 1.3.0：Space 级存储命令（snapshot/gc/pin）已退役，能力面不得再声明
    assert not any(
        command.split()[0] in {"snapshot", "gc", "pin"} for command in result["commands"]
    )
    # 退役后没有不可逆命令面
    assert result["irreversible"] == []


def test_version_receipt():
    code, receipt = _run("version")

    assert code == 0
    assert receipt["command"] == "version"
    assert receipt["result"]["version"] == "1.4.0"


# ---------------------------------------------------------------------------
# space
# ---------------------------------------------------------------------------


def test_space_init_creates_layout_and_gitignore(tmp_path):
    root = tmp_path / "fresh-space"

    code, receipt = _run("space", "init", str(root), "--name", "space_demo")

    assert code == 0
    assert receipt["command"] == "space init"
    assert receipt["status"] == "committed"
    result = receipt["result"]
    assert result["space_id"] == "space_demo"
    assert result["root_page_id"] == "page_root"
    assert result["gitignore"] == "created"
    assert "**/__files__/objects/" in result["gitignore_added"]
    assert (root / ".wiki" / "space.json").is_file()
    gitignore = (root / ".gitignore").read_text(encoding="utf-8")
    assert "**/__files__/objects/" in gitignore
    assert ".wiki/objects/" in gitignore
    assert ".wiki/trash/" in gitignore

    # 初始化后命令面直接可用
    code, listed = _run("page", "list", str(root))
    assert code == 0 and listed["result"]["count"] == 1


def test_space_init_rejects_existing_space(tmp_path):
    root = _init_space(tmp_path)

    code, receipt = _run("space", "init", str(root))

    assert code == 1
    assert receipt["status"] == "rejected"
    assert receipt["error"]["code"] == "target_not_empty"


# ---------------------------------------------------------------------------
#-A /-B：space_id 合法化 + 不静默覆盖既有内容


def test_space_init_default_name_produces_valid_space_id_and_page_list_works(tmp_path):
    """ -A：默认名（目录名）必须补 `space_` 前缀；否则 page list/verify 一律不可用。"""

    root = tmp_path / "plain-dir"

    code, receipt = _run("space", "init", str(root))
    assert code == 0 and receipt["status"] == "committed"
    assert receipt["result"]["space_id"] == "space_plain-dir"

    code, listed = _run("page", "list", str(root))
    assert code == 0 and listed["status"] == "ok"
    code, verified = _run("verify", str(root))
    assert code == 0 and verified["result"]["usable"] is True


def test_space_init_name_without_prefix_gets_space_prefix(tmp_path):
    root = tmp_path / "named-demo"

    code, receipt = _run("space", "init", str(root), "--name", "demo")

    assert code == 0
    assert receipt["result"]["space_id"] == "space_demo"


def test_space_init_invalid_prefixed_name_is_usage_error(tmp_path):
    """已带前缀的名字保留原样但仍过 `validate_space_id`：非法字符不静默改写。"""

    root = tmp_path / "bad-name"

    code, receipt = _run("space", "init", str(root), "--name", "space_bad name")

    assert code == 3
    assert receipt["status"] == "rejected"
    assert receipt["error"]["code"] == "usage_error"
    assert receipt["error"]["details"]["detail_code"] == "invalid_space_id"
    assert not (root / ".wiki").exists(), "校验失败必须发生在任何写入之前"


def test_space_init_rejects_existing_files_without_force(tmp_path):
    """ -B：目录里已有用户文件 → 拒绝且一个字节都不改（PRECIOUS 场景）。"""

    root = tmp_path / "precious"
    root.mkdir()
    (root / "__index__.md").write_bytes(b"PRECIOUS CONTENT\n")

    code, receipt = _run("space", "init", str(root))

    assert code == 1
    assert receipt["error"]["code"] == "target_not_empty"
    assert "__index__.md" in receipt["error"]["message"]
    assert (root / "__index__.md").read_bytes() == b"PRECIOUS CONTENT\n"
    assert not (root / ".wiki").exists()


def test_space_init_force_writes_space_files_and_keeps_user_files(tmp_path):
    root = tmp_path / "forced"
    root.mkdir()
    (root / "notes.md").write_bytes(b"USER NOTES\n")

    code, receipt = _run("space", "init", str(root), "--name", "space_forced", "--force")

    assert code == 0 and receipt["status"] == "committed"
    assert receipt["result"]["forced"] is True
    assert (root / ".wiki" / "space.json").is_file()
    assert (root / "__page__.json").is_file()
    assert (root / "__index__.md").read_bytes() == b""
    assert (root / "notes.md").read_bytes() == b"USER NOTES\n"
    # 强制初始化后，Space 必须立刻可读
    code, listed = _run("page", "list", str(root))
    assert code == 0 and listed["result"]["space_id"] == "space_forced"


def test_space_init_empty_existing_directory_is_normal_path(tmp_path):
    root = tmp_path / "empty-dir"
    root.mkdir()

    code, receipt = _run("space", "init", str(root), "--name", "space_empty")

    assert code == 0 and receipt["status"] == "committed"
    assert (root / ".wiki" / "space.json").is_file()


def test_space_init_force_does_not_rewrite_existing_space_identity(tmp_path):
    """`--force` 只覆盖必需文件；既存 Space 的身份（space_id）不允许被改写。"""

    root = _init_space(tmp_path)

    code, receipt = _run("space", "init", str(root), "--name", "space_other", "--force")

    assert code == 1
    assert receipt["error"]["code"] == "target_not_empty"
    assert "身份" in receipt["error"]["message"]


def test_space_inspect_flags_invalid_space_id(tmp_path):
    """ -7：inspect 的 usable 与 verify 同口径——非法 space_id 不装成可用。"""

    root = tmp_path / "bad-space"
    root.mkdir()
    fsfix.write_json(root, ".wiki/space.json", fsfix.space_meta(space_id="bad id"))
    fsfix.write_json(root, "__page__.json", fsfix.page_meta(fsfix.ROOT_ID))
    fsfix.write_text(root, "__index__.md", "根\n")

    code, receipt = _run("space", "inspect", str(root))

    assert code == 4
    assert receipt["status"] == "invalid"
    assert receipt["result"]["usable"] is False
    assert receipt["result"]["space_id_valid"] is False
    assert any("invalid_space_id" in note for note in receipt["result"]["notes"])

    code, verified = _run("verify", str(root))
    assert code == 4 and verified["status"] == "invalid"
    assert "invalid_space_id" in {item["code"] for item in verified["result"]["errors"]}


def test_space_inspect_reports_capability(tmp_path):
    root = _space(tmp_path)

    code, receipt = _run("space", "inspect", str(root))

    assert code == 0
    assert receipt["status"] == "ok"
    capability = receipt["result"]
    assert capability["usable"] is True
    assert capability["consistency"]["atomic"] is False
    assert "get_page" in capability["readable_implemented"]


def test_space_inspect_missing_directory_is_unavailable(tmp_path):
    code, receipt = _run("space", "inspect", str(tmp_path / "nope"))

    assert code == 4
    assert receipt["status"] == "unavailable"
    assert receipt["result"]["usable"] is False


# ---------------------------------------------------------------------------
# page / content / file
# ---------------------------------------------------------------------------


def test_page_list_returns_ids_paths_and_order(tmp_path):
    root = _space(tmp_path)

    code, receipt = _run("page", "list", str(root))

    assert code == 0
    result = receipt["result"]
    assert result["space_id"] == fsfix.SPACE_ID
    assert result["root_page_id"] == fsfix.ROOT_ID
    assert result["count"] == 4
    by_id = {row["page_id"]: row for row in result["pages"]}
    assert by_id[fsfix.ALPHA_ID]["path"] == "alpha"
    assert by_id[fsfix.BETA_ID]["parent_id"] == fsfix.ALPHA_ID
    assert by_id[fsfix.GAMMA_ID]["content_profile"] == "rich-block/v1"


def test_page_get_rich_page_reports_block_ids(tmp_path):
    root = _space(tmp_path)

    code, receipt = _run("page", "get", str(root), "--page", fsfix.GAMMA_ID)

    assert code == 0
    result = receipt["result"]
    assert result["path"] == "gamma"
    assert result["block_ids"] == ["b_c1"]
    assert result["revision"].startswith("rev-")


def test_page_get_missing_is_rejected_exit_1(tmp_path):
    root = _space(tmp_path)

    code, receipt = _run("page", "get", str(root), "--page", "page_ghost")

    assert code == 1
    assert receipt["status"] == "rejected"
    assert receipt["error"]["code"] == "page_not_found"


def test_content_read_plain_returns_authority_text_and_degradations(tmp_path):
    root = _space(tmp_path)

    code, receipt = _run("content", "read", str(root), "--page", fsfix.ALPHA_ID)

    assert code == 0
    result = receipt["result"]
    assert result["authority"] == "__index__.md"
    assert result["text"] == fsfix.ALPHA_BODY
    assert result["content"]["blocks"]
    assert result["degradations"] == []


def test_content_read_rich_uses_content_json_authority(tmp_path):
    root = _space(tmp_path)

    code, receipt = _run("content", "read", str(root), "--page", fsfix.GAMMA_ID)

    assert code == 0
    result = receipt["result"]
    assert result["authority"] == "__content__.json"
    assert result["content"]["blocks"][0]["id"] == "b_c1"
    assert "见" in result["text"]


def test_file_list_only_returns_owned_files(tmp_path):
    root = _space(tmp_path)

    code, receipt = _run("file", "list", str(root), "--page", fsfix.ALPHA_ID)
    assert code == 0
    result = receipt["result"]
    assert result["count"] == 1
    entry = result["files"][0]
    assert entry["file_id"] == fsfix.FILE_ID
    assert entry["sha256"] == fsfix.REPORT_SHA
    assert entry["path"] == "alpha/__files__/report.md"

    code, receipt = _run("file", "list", str(root), "--page", fsfix.GAMMA_ID)
    assert code == 0 and receipt["result"]["count"] == 0


def test_file_copy_out_writes_materialised_text_bytes(tmp_path):
    """text 条目：按 --page/--file 定位 manifest，把物化视图字节复制出去。"""

    root = _space(tmp_path)
    target = tmp_path / "exports" / "report.md"
    target.parent.mkdir()

    code, receipt = _run(
        "file",
        "copy-out",
        str(root),
        "--page",
        fsfix.ALPHA_ID,
        "--file",
        fsfix.FILE_ID,
        "--out",
        str(target),
    )

    assert code == 0
    assert receipt["status"] == "committed"
    result = receipt["result"]
    assert result["page_id"] == fsfix.ALPHA_ID
    assert result["file_id"] == fsfix.FILE_ID
    assert result["sha256"] == fsfix.REPORT_SHA
    assert result["bytes"] == len(fsfix.REPORT_BYTES)
    assert target.read_bytes() == fsfix.REPORT_BYTES


def test_file_copy_out_prefers_page_object_store(tmp_path):
    """objects 条目：读 Page 自持对象区（物化视图被改坏也不影响权威字节）。"""

    from arca_wiki.adapters.filesystem import layout as L
    from arca_wiki.adapters.filesystem import objects as O

    root = _space(tmp_path)
    entry = {
        "file_id": fsfix.FILE_ID,
        "path": "report.md",
        "media_type": "text/markdown",
        "sha256": fsfix.REPORT_SHA,
        "size": len(fsfix.REPORT_BYTES),
        "storage": "objects",
    }
    fsfix.write_json(root, "alpha/__files__/manifest.json", fsfix.manifest([entry], schema=L.FILES_SCHEMA_V2))
    fsfix.write_bytes(root, O.object_rel("alpha", fsfix.REPORT_SHA), fsfix.REPORT_BYTES)
    fsfix.write_bytes(root, "alpha/__files__/report.md", b"stale materialised view\n")
    target = tmp_path / "exports" / "report.md"
    target.parent.mkdir()

    code, receipt = _run(
        "file",
        "copy-out",
        str(root),
        "--page",
        fsfix.ALPHA_ID,
        "--file",
        fsfix.FILE_ID,
        "--out",
        str(target),
    )

    assert code == 0
    assert receipt["result"]["sha256"] == fsfix.REPORT_SHA
    assert target.read_bytes() == fsfix.REPORT_BYTES


def test_file_copy_out_pointer_has_dedicated_error(tmp_path):
    """对象是未拉取的 LFS 指针 → 专用错误码 object_not_fetched（不泛化为 io_error）。"""

    from arca_wiki.adapters.filesystem import layout as L
    from arca_wiki.adapters.filesystem import objects as O

    root = _space(tmp_path)
    entry = {
        "file_id": fsfix.FILE_ID,
        "path": "report.md",
        "media_type": "text/markdown",
        "sha256": fsfix.REPORT_SHA,
        "size": len(fsfix.REPORT_BYTES),
        "storage": "objects",
    }
    fsfix.write_json(root, "alpha/__files__/manifest.json", fsfix.manifest([entry], schema=L.FILES_SCHEMA_V2))
    pointer = (
        b"version https://git-lfs.github.com/spec/v1\n"
        b"oid sha256:" + fsfix.REPORT_SHA.encode("ascii") + b"\n"
        b"size " + str(len(fsfix.REPORT_BYTES)).encode("ascii") + b"\n"
    )
    fsfix.write_bytes(root, O.object_rel("alpha", fsfix.REPORT_SHA), pointer)
    target = tmp_path / "exports" / "report.md"
    target.parent.mkdir()

    code, receipt = _run(
        "file",
        "copy-out",
        str(root),
        "--page",
        fsfix.ALPHA_ID,
        "--file",
        fsfix.FILE_ID,
        "--out",
        str(target),
    )

    assert code != 0
    from arca_wiki import cli as cli_mod

    assert receipt["error"]["code"] == cli_mod.CLI_CODE_OBJECT_NOT_FETCHED
    assert cli_mod.CLI_CODE_OBJECT_NOT_FETCHED == "object_not_fetched"
    assert "git lfs pull" in receipt["error"]["message"] + str(receipt["error"].get("details") or "")
    assert not target.exists()


def test_file_copy_out_unknown_file_is_rejected(tmp_path):
    root = _space(tmp_path)

    code, receipt = _run(
        "file",
        "copy-out",
        str(root),
        "--page",
        fsfix.ALPHA_ID,
        "--file",
        "file_ghost",
        "--out",
        str(tmp_path / "out.bin"),
    )

    assert code == 1
    assert receipt["error"]["code"] == "file_not_found"


def _object_entry():
    """`alpha` 页的一条 `storage: objects` 清单条目（对象按 REPORT_SHA 内容寻址）。"""

    return {
        "file_id": fsfix.FILE_ID,
        "path": "report.md",
        "media_type": "text/markdown",
        "sha256": fsfix.REPORT_SHA,
        "size": len(fsfix.REPORT_BYTES),
        "storage": "objects",
    }


def _space_with_object_entry(tmp_path):
    from arca_wiki.adapters.filesystem import layout as L

    root = _space(tmp_path)
    fsfix.write_json(
        root, "alpha/__files__/manifest.json", fsfix.manifest([_object_entry()], schema=L.FILES_SCHEMA_V2)
    )
    target = tmp_path / "exports" / "report.md"
    target.parent.mkdir()
    return root, target


def test_file_copy_out_missing_object_maps_to_object_missing(tmp_path):
    """SF-17：对象落点不存在（`E_PATH_MISSING`）→ CLI 码 `object_missing`。"""

    root, target = _space_with_object_entry(tmp_path)

    code, receipt = _run(
        "file",
        "copy-out",
        str(root),
        "--page",
        fsfix.ALPHA_ID,
        "--file",
        fsfix.FILE_ID,
        "--out",
        str(target),
    )

    assert code == 4
    assert receipt["error"]["code"] == "object_missing"
    assert not target.exists()


def test_file_copy_out_corrupt_object_is_caught_by_load_not_by_code_table(tmp_path):
    """SF-17：`object_corrupt` 在 CLI 层**不可达**——坏字节先在 `load_space` 判成
    `file_hash_mismatch` 结构错误（`invalid_tree`，退 1），轮不到 copy-out 的码表。

    所以这里锁「实际可达的那一层」；码表里 `E_OBJECT_CORRUPT → object_corrupt` 的登记
    由 `test_copy_out_adapter_code_table_is_explicit` 覆盖（不假装能端到端触发）。
    """

    from arca_wiki.adapters.filesystem import objects as O

    root, target = _space_with_object_entry(tmp_path)
    fsfix.write_bytes(root, O.object_rel("alpha", fsfix.REPORT_SHA), b"not the real bytes\n")

    code, receipt = _run(
        "file",
        "copy-out",
        str(root),
        "--page",
        fsfix.ALPHA_ID,
        "--file",
        fsfix.FILE_ID,
        "--out",
        str(target),
    )

    assert code == 1
    assert receipt["error"]["code"] == "invalid_tree"
    assert "file_hash_mismatch" in receipt["error"]["message"]
    assert not target.exists()


def test_file_copy_out_unknown_adapter_code_falls_back_to_io_error(tmp_path, monkeypatch):
    """SF-17：适配器抛出未登记码 → 回落 `io_error`（不透传未知码，回执可读）。"""

    from arca_wiki import cli as cli_mod
    from arca_wiki import fsops

    root, target = _space_with_object_entry(tmp_path)

    def _boom(*_args, **_kwargs):
        raise fsops.PathGuardError("E_FUTURE_CODE", "适配器以后才会有的码", "alpha/__files__/objects/x")

    monkeypatch.setattr(cli_mod.objects, "get", _boom)

    code, receipt = _run(
        "file",
        "copy-out",
        str(root),
        "--page",
        fsfix.ALPHA_ID,
        "--file",
        fsfix.FILE_ID,
        "--out",
        str(target),
    )

    assert code == 4
    assert receipt["error"]["code"] == "io_error"
    assert receipt["error"]["message"] == "适配器以后才会有的码"
    assert "detail_code" not in (receipt["error"].get("details") or {})
    assert not target.exists()


def test_copy_out_adapter_code_table_is_explicit():
    """SF-17：码表逐项锁定（`object_corrupt` 端到端不可达，这里守住它的登记不丢）。"""

    from arca_wiki import cli as cli_mod
    from arca_wiki import fsops
    from arca_wiki.adapters.filesystem import objects as O

    assert cli_mod._ADAPTER_ERROR_CODES == {
        fsops.E_PATH_MISSING: "object_missing",
        O.E_OBJECT_NOT_FETCHED: "object_not_fetched",
        O.E_OBJECT_CORRUPT: "object_corrupt",
    }



# ---------------------------------------------------------------------------
# verify
# ---------------------------------------------------------------------------


def test_verify_clean_space_is_ok(tmp_path):
    root = _space(tmp_path)

    code, receipt = _run("verify", str(root))

    assert code == 0
    result = receipt["result"]
    assert receipt["status"] == "ok"
    assert result["usable"] is True
    assert result["counts"]["pages"] == 4
    assert result["errors"] == []
    assert result["breadcrumb"] == []


def test_verify_broken_body_is_invalid_exit_4(tmp_path):
    root = _space(tmp_path)
    (root / "alpha" / "__index__.md").unlink()

    code, receipt = _run("verify", str(root))

    assert code == 4
    assert receipt["status"] == "invalid"
    assert "missing_content_authority" in {item["code"] for item in receipt["result"]["errors"]}


def test_verify_reports_breadcrumb_separately(tmp_path):
    root = _space(tmp_path)
    fsfix.write_json(
        root,
        ".wiki/.incomplete-publish.json",
        {"schema": "wiki-publish-breadcrumb/v1", "failed_at": "gamma/__page__.json", "published": []},
    )

    code, receipt = _run("verify", str(root))

    assert code == 0  # 面包屑是报告项，不改可用性
    result = receipt["result"]
    assert result["usable"] is True
    assert [item["code"] for item in result["breadcrumb"]] == ["post_publish_mixed_state"]


def test_verify_lists_placeholders_for_unreadable_bytes(tmp_path, monkeypatch):
    """ -C：占位/不可读必须出现在 `placeholders`（正文与附件两个族码都要收）。"""

    from arca_wiki import fsops as fsops_mod

    root = _space(tmp_path)
    real = fsops_mod.read_guarded

    def guarded(directory, value, **kwargs):
        if str(value).endswith(("alpha/__index__.md", "alpha/__files__/report.md")):
            raise fsops_mod.PathGuardError(
                fsops_mod.E_OFFLINE_PLACEHOLDER, "模拟云占位", str(value)
            )
        return real(directory, value, **kwargs)

    monkeypatch.setattr(fsops_mod, "read_guarded", guarded)
    code, receipt = _run("verify", str(root))

    assert code == 4
    result = receipt["result"]
    assert result["usable"] is False
    codes = {item["code"] for item in result["placeholders"]}
    assert codes == {"bytes_unavailable", "file_bytes_unavailable"}
    assert {item["object_id"] for item in result["placeholders"]} >= {fsfix.FILE_ID}


# ---------------------------------------------------------------------------
# 用法错误（click 默认 2 → 协议 3）：


def test_missing_argument_exit_3_with_receipt(capsys):
    code = main(["page", "get", "some-dir"])

    assert code == 3
    payload = _receipt(capsys.readouterr().out)
    assert payload["status"] == "rejected"
    assert payload["error"]["code"] == "usage_error"
    assert payload["command"].startswith("page get")


def test_unknown_command_exit_3(capsys):
    code = main(["no-such-command"])

    assert code == 3
    payload = _receipt(capsys.readouterr().out)
    assert payload["error"]["code"] == "usage_error"


def test_read_command_on_missing_space_is_invalid(tmp_path):
    code, receipt = _run("page", "list", str(tmp_path / "nope"))

    assert code in (1, 4)
    assert receipt["status"] in ("rejected", "unavailable", "invalid")
    assert receipt["error"] is not None

# ---------------------------------------------------------------------------
# verify：完整性段落（version-chain M1-B）
# ---------------------------------------------------------------------------


def _objects_page(root):
    from arca_wiki.adapters.filesystem import layout as L
    from arca_wiki.adapters.filesystem import objects as O

    entry = {
        "file_id": fsfix.FILE_ID,
        "path": "report.md",
        "media_type": "text/markdown",
        "sha256": fsfix.REPORT_SHA,
        "size": len(fsfix.REPORT_BYTES),
        "storage": "objects",
    }
    fsfix.write_json(root, "alpha/__files__/manifest.json", fsfix.manifest([entry], schema=L.FILES_SCHEMA_V2))
    fsfix.write_bytes(root, O.object_rel("alpha", fsfix.REPORT_SHA), fsfix.REPORT_BYTES)
    return O


def test_verify_reports_integrity_section(tmp_path):
    root = _space(tmp_path)
    _objects_page(root)

    code, receipt = _run("verify", str(root))

    assert code == 0
    result = receipt["result"]
    # 既有字段一个不删（避免破坏外部脚本）
    for key in ("usable", "counts", "errors", "placeholders", "breadcrumb", "notices"):
        assert key in result
    integrity = result["integrity"]
    assert integrity["state"] == "complete"
    assert integrity["counts"]["pages"] == 4
    assert integrity["counts"]["broken"] == 0
    assert integrity["reference_only"] == 0
    alpha = next(p for p in integrity["pages"] if p["page_id"] == fsfix.ALPHA_ID)
    assert alpha["state"] == "complete"
    assert alpha["counts"]["ok"] == 1


def test_verify_integrity_broken_lists_incomplete_detail(tmp_path):
    root = _space(tmp_path)
    O = _objects_page(root)
    # 对象与物化视图都删掉 → 字节缺失
    (root / O.object_rel("alpha", fsfix.REPORT_SHA)).unlink()
    (root / "alpha" / "__files__" / "report.md").unlink()

    code, receipt = _run("verify", str(root))

    assert code == 4
    result = receipt["result"]
    integrity = result["integrity"]
    assert integrity["state"] == "broken"
    alpha = next(p for p in integrity["pages"] if p["page_id"] == fsfix.ALPHA_ID)
    assert alpha["state"] == "broken"
    assert [item["file_id"] for item in alpha["incomplete"]] == [fsfix.FILE_ID]

def test_verify_malformed_sha256_is_invalid_not_indeterminate(tmp_path):
    """P2-1：畸形 sha256（objects）必须如实 invalid + 带 integrity 段，不得退化为 indeterminate。"""

    from arca_wiki.adapters.filesystem import layout as L

    root = _space(tmp_path)
    entry = {
        "file_id": fsfix.FILE_ID,
        "path": "report.md",
        "media_type": "text/markdown",
        "sha256": "A" * 64,
        "size": len(fsfix.REPORT_BYTES),
        "storage": "objects",
    }
    fsfix.write_json(root, "alpha/__files__/manifest.json", fsfix.manifest([entry], schema=L.FILES_SCHEMA_V2))

    code, receipt = _run("verify", str(root))

    assert code == 4
    assert receipt["status"] == "invalid"
    assert "invalid_files_manifest" in {item["code"] for item in receipt["result"]["errors"]}
    assert receipt["result"]["integrity"]["state"] == "broken"
