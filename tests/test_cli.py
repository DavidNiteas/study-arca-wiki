"""P1.6 CLI 行为测试：回执 schema / 状态词 / 退出码 / 关键路径（命令面全量）。

沿用 forge `tests/test_cli.py` 的惯法：

* 正常路径用 `CliRunner`（回执由 `receipt_command` 产出，退出码即协议码）；
* **用法错误**必须经 `main()` 测（click 默认 2 → 协议 3 的映射发生在 `run_app`）；
* stdout 必须**恰一行 JSON**，人类可读诊断只许走 stderr。

夹具一律用 `fsfix.make_space` 手写磁盘（与 P1.3 同精神：不让被测写入面自证）。
"""

from __future__ import annotations

import contextlib
import io
import json

import fsfix
from arca_wiki import store as S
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
# 握手面
# ---------------------------------------------------------------------------


def test_capabilities_receipt_lists_command_surface():
    code, receipt = _run("capabilities")

    assert code == 0
    assert receipt["schema"] == "forge.cli-receipt/1"
    assert receipt["tool"] == "study-arca-wiki"
    assert receipt["status"] == "ok"
    result = receipt["result"]
    assert result["receipt_schema"] == "forge.cli-receipt/1"
    assert result["modules"]["cli"] == "implemented (P1.6)"
    assert {"snapshot create", "gc apply", "pin add", "verify"} <= set(result["commands"])
    # 不可逆动作显式登记（MCP 桥派生时排除）
    assert result["irreversible"] == ["gc apply", "gc purge", "pin remove"]


def test_version_receipt():
    code, receipt = _run("version")

    assert code == 0
    assert receipt["command"] == "version"
    assert receipt["result"]["version"] == "0.1.0"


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
    assert result["gitignore"] == "written"
    assert (root / ".wiki" / "space.json").is_file()
    assert ".wiki/objects/" in (root / ".gitignore").read_text(encoding="utf-8")

    # 初始化后命令面直接可用
    code, listed = _run("page", "list", str(root))
    assert code == 0 and listed["result"]["count"] == 1


def test_space_init_rejects_existing_space(tmp_path):
    root = _init_space(tmp_path)

    code, receipt = _run("space", "init", str(root))

    assert code == 1
    assert receipt["status"] == "rejected"
    assert receipt["error"]["code"] == "target_not_empty"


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
    assert result["authority"] == "index.md"
    assert result["text"] == fsfix.ALPHA_BODY
    assert result["content"]["blocks"]
    assert result["degradations"] == []


def test_content_read_rich_uses_content_json_authority(tmp_path):
    root = _space(tmp_path)

    code, receipt = _run("content", "read", str(root), "--page", fsfix.GAMMA_ID)

    assert code == 0
    result = receipt["result"]
    assert result["authority"] == "content.json"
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
    assert entry["path"] == "alpha/files/report.md"

    code, receipt = _run("file", "list", str(root), "--page", fsfix.GAMMA_ID)
    assert code == 0 and receipt["result"]["count"] == 0


def test_file_copy_out_writes_bytes_from_cas(tmp_path):
    root = _space(tmp_path)
    code, receipt = _run("snapshot", "create", str(root), "--label", "before-copy")
    assert code == 0
    target = tmp_path / "exports" / "report.md"
    target.parent.mkdir()

    code, receipt = _run(
        "file", "copy-out", str(root), "--digest", fsfix.REPORT_SHA, "--out", str(target)
    )

    assert code == 0
    assert receipt["status"] == "committed"
    assert receipt["result"]["bytes"] == len(fsfix.REPORT_BYTES)
    assert target.read_bytes() == fsfix.REPORT_BYTES


def test_file_copy_out_missing_object_exit_4(tmp_path):
    root = _space(tmp_path)

    code, receipt = _run(
        "file",
        "copy-out",
        str(root),
        "--digest",
        "a" * 64,
        "--out",
        str(tmp_path / "out.bin"),
    )

    assert code == 4
    assert receipt["error"]["code"] == "object_missing"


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
    (root / "alpha" / "index.md").unlink()

    code, receipt = _run("verify", str(root))

    assert code == 4
    assert receipt["status"] == "invalid"
    assert "missing_content_authority" in {item["code"] for item in receipt["result"]["errors"]}


def test_verify_reports_breadcrumb_separately(tmp_path):
    root = _space(tmp_path)
    fsfix.write_json(
        root,
        ".wiki/.incomplete-publish.json",
        {"schema": "wiki-publish-breadcrumb/v1", "failed_at": "gamma/page.json", "published": []},
    )

    code, receipt = _run("verify", str(root))

    assert code == 0  # 面包屑是报告项，不改可用性
    result = receipt["result"]
    assert result["usable"] is True
    assert [item["code"] for item in result["breadcrumb"]] == ["post_publish_mixed_state"]


# ---------------------------------------------------------------------------
# snapshot（显式版本法）
# ---------------------------------------------------------------------------


def test_snapshot_create_appends_ledger_row_with_command_trigger(tmp_path):
    root = _space(tmp_path)

    code, receipt = _run("snapshot", "create", str(root), "--label", "baseline")

    assert code == 0
    assert receipt["status"] == "committed"
    result = receipt["result"]
    assert result["seq"] == 1
    assert result["snap_id"].startswith("snap_")
    assert result["objects"] == 1
    assert json.loads(result["trigger"]) == {"kind": "command", "label": "baseline"}

    # 账本是权威：行在、可解释
    view = S.FilesystemStore.open(root).ledger.view()
    assert view.head.snap_id == result["snap_id"]


def test_snapshot_create_with_parent_links_to_head(tmp_path):
    root = _space(tmp_path)
    _, first = _run("snapshot", "create", str(root), "--label", "one")
    head = first["result"]["snap_id"]

    code, receipt = _run(
        "snapshot", "create", str(root), "--label", "two", "--parent", head
    )

    assert code == 0
    assert receipt["result"]["parent"] == head
    assert receipt["result"]["seq"] == 2


def test_snapshot_create_wrong_parent_is_rejected(tmp_path):
    root = _space(tmp_path)
    _run("snapshot", "create", str(root), "--label", "one")

    code, receipt = _run(
        "snapshot", "create", str(root), "--label", "two", "--parent", "snap_ghost"
    )

    assert code == 1
    assert receipt["error"]["code"] == "snapshot_conflict"
    assert receipt["error"]["details"]["detail_code"] == "ledger_parent_mismatch"


def test_snapshot_list_shows_head_and_states(tmp_path):
    root = _space(tmp_path)
    _run("snapshot", "create", str(root), "--label", "one")
    _, second = _run("snapshot", "create", str(root), "--label", "two")

    code, receipt = _run("snapshot", "list", str(root))

    assert code == 0
    result = receipt["result"]
    assert result["head"] == second["result"]["snap_id"]
    assert result["count"] == 2
    assert {row["state"] for row in result["snapshots"]} == {"active"}


def test_snapshot_show_head_returns_document(tmp_path):
    root = _space(tmp_path)
    _, created = _run("snapshot", "create", str(root), "--label", "one")

    code, receipt = _run("snapshot", "show", str(root), "--snap", "head")

    assert code == 0
    result = receipt["result"]
    assert result["record"]["snap_id"] == created["result"]["snap_id"]
    assert result["document"]["schema"] == "arca-wiki/snapshot/v1"
    assert result["document"]["semantic_hash"] == created["result"]["semantic_hash"]


def test_snapshot_show_unknown_is_rejected(tmp_path):
    root = _space(tmp_path)

    code, receipt = _run("snapshot", "show", str(root), "--snap", "snap_ghost")

    assert code == 1
    assert receipt["error"]["code"] == "snapshot_not_found"


def test_snapshot_diff_same_snapshot_is_unproven_not_equal(tmp_path):
    root = _space(tmp_path)
    _, created = _run("snapshot", "create", str(root), "--label", "one")
    snap_id = created["result"]["snap_id"]

    code, receipt = _run("snapshot", "diff", str(root), "--a", snap_id, "--b", "head")

    assert code == 0
    result = receipt["result"]
    assert result["schema"] == "wiki-diff/v1"
    # 开放目录读 = mixed：语义同一份，但一致性等级不允许宣称「证明相等」（契约 §12.3）
    assert result["overall"] == "unproven"
    assert result["equivalent"] is False
    # 三个维度各自无差异；「不可证明」来自一致性等级（mixed），不是内容差异
    assert set(result["dimensions"].values()) == {"equal"}


def test_snapshot_create_rejects_half_published_state_exit_2(tmp_path):
    root = _space(tmp_path)
    fsfix.write_json(
        root,
        ".wiki/.incomplete-publish.json",
        {"schema": "wiki-publish-breadcrumb/v1", "failed_at": "gamma/page.json", "published": []},
    )

    code, receipt = _run("snapshot", "create", str(root), "--label", "nope")

    assert code == 2
    assert receipt["status"] == "indeterminate"
    assert receipt["error"]["code"] == "invalid_tree"
    assert "未闭合" in receipt["error"]["message"]


def test_snapshot_create_on_broken_tree_is_rejected(tmp_path):
    root = _space(tmp_path)
    (root / "alpha" / "page.json").unlink()

    code, receipt = _run("snapshot", "create", str(root), "--label", "nope")

    assert code == 1
    assert receipt["status"] == "rejected"
    assert receipt["error"]["code"] == "invalid_tree"


# ---------------------------------------------------------------------------
# gc（三段式 + 防护参数）
# ---------------------------------------------------------------------------


def test_gc_scan_empty_space_reports_zero_orphans(tmp_path):
    root = _init_space(tmp_path)

    code, receipt = _run("gc", "scan", str(root))

    assert code == 0
    result = receipt["result"]
    assert result["orphans"] == []
    assert result["reclaimable_bytes"] == 0
    assert len(result["plan_hash"]) == 64


def test_gc_apply_stale_plan_hash_exit_3(tmp_path):
    root = _init_space(tmp_path)

    code, receipt = _run("gc", "apply", str(root), "--plan-hash", "0" * 64)

    assert code == 3
    assert receipt["status"] == "rejected"
    assert receipt["error"]["code"] == "plan_mismatch"


def test_gc_scan_apply_trash_purge_full_cycle(tmp_path):
    root = _init_space(tmp_path)
    orphan = S.FilesystemStore.open(root).cas.put(b"orphan-bytes")

    _, scanned = _run("gc", "scan", str(root))
    plan_hash = scanned["result"]["plan_hash"]
    assert [item["sha256"] for item in scanned["result"]["orphans"]] == [orphan]

    code, applied = _run("gc", "apply", str(root), "--plan-hash", plan_hash)
    assert code == 0 and applied["status"] == "committed"
    assert [item["sha256"] for item in applied["result"]["moved"]] == [orphan]

    code, trash = _run("gc", "trash", str(root))
    assert code == 0
    assert trash["result"]["count"] == 1
    day = trash["result"]["dates"][0]

    code, purged = _run("gc", "purge", str(root), "--date", day)
    assert code == 0 and purged["result"]["count"] == 1

    code, trash = _run("gc", "trash", str(root))
    assert trash["result"]["count"] == 0


def test_gc_apply_partial_failure_is_exit_2(tmp_path, monkeypatch):
    """部分对象已进 trash 后失败 = 「部分未知」档（退出码 2），不是 I/O 损坏（4）。"""

    root = _init_space(tmp_path)
    store = S.FilesystemStore.open(root)
    store.cas.put(b"one")
    store.cas.put(b"two")
    _, scanned = _run("gc", "scan", str(root))
    plan_hash = scanned["result"]["plan_hash"]

    real = S.FilesystemTrash.sink
    calls = {"n": 0}

    def flaky(self, orphan):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("disk full")
        return real(self, orphan)

    monkeypatch.setattr(S.FilesystemTrash, "sink", flaky)
    code, receipt = _run("gc", "apply", str(root), "--plan-hash", plan_hash)

    assert code == 2
    assert receipt["status"] == "partial"
    assert receipt["error"]["code"] == "invalid_tree"
    assert receipt["error"]["details"]["detail_code"] == "gc_apply_incomplete"
    assert receipt["error"]["details"]["moved"], "已移动的对象必须如实报告"
    assert receipt["error"]["details"]["failed"]


def test_gc_purge_requires_date_usage_error(capsys):
    code = main(["gc", "purge", "some-dir"])

    assert code == 3
    payload = _receipt(capsys.readouterr().out)
    assert payload["error"]["code"] == "usage_error"


def test_gc_purge_invalid_date_is_usage_error(tmp_path):
    root = _init_space(tmp_path)

    code, receipt = _run("gc", "purge", str(root), "--date", "not-a-date")

    assert code == 3
    assert receipt["error"]["code"] == "usage_error"


# ---------------------------------------------------------------------------
# pin
# ---------------------------------------------------------------------------


def test_pin_add_snapshot_then_list(tmp_path):
    root = _init_space(tmp_path)

    code, receipt = _run("pin", "add", str(root), "--snapshot", "snap_keep", "--reason", "证据")
    assert code == 0 and receipt["status"] == "committed"
    assert receipt["result"]["pin"] == {"kind": "snapshot", "id": "snap_keep"}

    code, listed = _run("pin", "list", str(root))
    assert code == 0
    result = listed["result"]
    assert result["count"] == 1
    assert result["entries"][0]["reason"] == "证据"
    assert len(result["digest"]) == 64


def test_pin_add_object_requires_digest_shape(tmp_path):
    root = _init_space(tmp_path)

    code, receipt = _run("pin", "add", str(root), "--object", "not-a-digest", "--reason", "x")

    assert code == 1
    assert receipt["error"]["code"] == "invalid_tree"
    assert receipt["error"]["details"]["detail_code"] == "pins_invalid"


def test_pin_add_requires_exactly_one_target(tmp_path):
    root = _init_space(tmp_path)

    code, receipt = _run(
        "pin", "add", str(root), "--snapshot", "snap_keep", "--object", "a" * 64, "--reason", "x"
    )
    assert code == 3
    assert receipt["error"]["code"] == "usage_error"

    code, receipt = _run("pin", "add", str(root), "--reason", "x")
    assert code == 3
    assert receipt["error"]["code"] == "usage_error"


def test_pin_remove_missing_target_is_rejected(tmp_path):
    root = _init_space(tmp_path)

    code, receipt = _run("pin", "remove", str(root), "--target", "snap_ghost")

    assert code == 1
    assert receipt["error"]["code"] == "pin_conflict"
    assert receipt["error"]["details"]["missing"] is True


def test_pin_remove_infers_kind_from_table(tmp_path):
    root = _init_space(tmp_path)
    store = S.FilesystemStore.open(root)
    digest = store.cas.put(b"pinned")
    _run("pin", "add", str(root), "--object", digest, "--reason", "keep")

    code, receipt = _run("pin", "remove", str(root), "--target", digest)

    assert code == 0
    assert receipt["result"]["removed"] == {"kind": "object", "id": digest}
    _, listed = _run("pin", "list", str(root))
    assert listed["result"]["count"] == 0


# ---------------------------------------------------------------------------
# 用法错误（click 默认 2 → 协议 3）
# ---------------------------------------------------------------------------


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
