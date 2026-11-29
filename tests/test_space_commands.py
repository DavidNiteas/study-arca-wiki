"""契约 Adapter §2 / Page §2 / §6：命令对象与 apply_command（不可变更新）。"""

from __future__ import annotations

import wikifx as fx

import pytest

from arca_wiki.core.content import ast
from arca_wiki.core.content.page import PROFILE_RICH
from arca_wiki.core.errors import CommandRejected
from arca_wiki.core.identity import order as order_module
from arca_wiki.core.space import commands as cmds
from arca_wiki.core.space.invariants import is_valid_space, validate_space
from arca_wiki.core.space.model import children


def fresh_ids() -> cmds.SequenceIdSource:
    return cmds.SequenceIdSource(start=1)


def revision_source(model) -> cmds.RevisionSequence:
    return cmds.revision_sequence_for(model)


def apply(model, command, *, ids=None, revisions=None):
    return cmds.apply_command(
        model,
        command,
        revisions=revisions or revision_source(model),
        id_source=ids or fresh_ids(),
    )


# ---------------------------------------------------------------------------
# CreatePage
# ---------------------------------------------------------------------------


def test_create_page_appends_after_existing_siblings():
    model = fx.simple_space()
    new_model, receipt = apply(model, cmds.CreatePage(parent_id="page_root", title="B"))
    assert receipt.status == "committed"
    assert receipt.command == "create_page"
    created = new_model.pages[receipt.affected["pages"][0]]
    assert created.parent_id == "page_root"
    assert (created.order, created.title) == ("001024", "B")
    assert [record.page_id for record in children(new_model, "page_root")][-1] == created.page_id
    assert is_valid_space(new_model)


def test_create_page_with_duplicate_id_is_rejected():
    model = fx.simple_space()
    with pytest.raises(CommandRejected) as excinfo:
        apply(model, cmds.CreatePage(parent_id="page_root", page_id="page_a"))
    assert excinfo.value.code == "duplicate_id"


def test_create_page_with_missing_parent_is_rejected():
    model = fx.simple_space()
    with pytest.raises(CommandRejected) as excinfo:
        apply(model, cmds.CreatePage(parent_id="page_ghost"))
    assert excinfo.value.code == "page_not_found"


def test_create_page_with_colliding_order_is_rejected():
    model = fx.simple_space()
    with pytest.raises(CommandRejected) as excinfo:
        apply(model, cmds.CreatePage(parent_id="page_root", order="000000"))
    assert excinfo.value.code == "invalid_tree"


def test_create_page_with_invalid_payload_is_rejected():
    model = fx.simple_space()
    with pytest.raises(CommandRejected) as excinfo:
        apply(model, cmds.CreatePage(parent_id="page_root", content_profile="rich-block/v9"))
    assert excinfo.value.code == "usage_error"


# ---------------------------------------------------------------------------
# MovePage
# ---------------------------------------------------------------------------


def test_move_page_changes_parent_and_order():
    model = fx.judgment_start()
    new_model, _ = apply(model, cmds.MovePage(page_id="page_b", new_parent_id="page_c"))
    assert new_model.pages["page_b"].parent_id == "page_c"
    assert new_model.pages["page_b"].page_id == "page_b"
    assert [record.page_id for record in children(new_model, "page_c")] == ["page_b"]


def test_move_page_into_own_descendant_is_rejected():
    model = fx.judgment_start()
    with pytest.raises(CommandRejected) as excinfo:
        apply(model, cmds.MovePage(page_id="page_a", new_parent_id="page_b"))
    assert excinfo.value.code == "invalid_tree"


def test_root_page_cannot_be_moved():
    model = fx.judgment_start()
    with pytest.raises(CommandRejected) as excinfo:
        apply(model, cmds.MovePage(page_id="page_root", new_parent_id="page_a"))
    assert excinfo.value.code == "invalid_tree"


def test_move_into_missing_parent_is_rejected():
    model = fx.judgment_start()
    with pytest.raises(CommandRejected) as excinfo:
        apply(model, cmds.MovePage(page_id="page_b", new_parent_id="page_ghost"))
    assert excinfo.value.code == "page_not_found"


# ---------------------------------------------------------------------------
# ReorderPages
# ---------------------------------------------------------------------------


def test_reorder_pages_requires_complete_sibling_set():
    model = fx.judgment_start()
    new_model, receipt = apply(
        model, cmds.ReorderPages(parent_id="page_root", ordered_page_ids=("page_c", "page_a"))
    )
    assert receipt.command == "reorder_pages"
    assert [record.page_id for record in children(new_model, "page_root")] == ["page_c", "page_a"]


def test_reorder_pages_partial_set_is_rejected():
    model = fx.judgment_start()
    with pytest.raises(CommandRejected) as excinfo:
        apply(model, cmds.ReorderPages(parent_id="page_root", ordered_page_ids=("page_a",)))
    assert excinfo.value.code == "invalid_tree"


def test_reorder_pages_duplicate_ids_are_rejected():
    model = fx.judgment_start()
    with pytest.raises(CommandRejected) as excinfo:
        apply(
            model,
            cmds.ReorderPages(parent_id="page_root", ordered_page_ids=("page_a", "page_a", "page_c")),
        )
    assert excinfo.value.code == "invalid_tree"


# ---------------------------------------------------------------------------
# WriteContent / RenamePage
# ---------------------------------------------------------------------------


def test_write_content_updates_revision_and_content():
    model = fx.judgment_start()
    new_model, _ = apply(
        model, cmds.WriteContent(page_id="page_b", content_profile="plain-markdown/v1", content="结论：不支持")
    )
    assert new_model.pages["page_b"].content == "结论：不支持"
    assert new_model.pages["page_b"].revision != model.pages["page_b"].revision


def test_write_content_revision_conflict():
    model = fx.judgment_start()
    with pytest.raises(CommandRejected) as excinfo:
        apply(
            model,
            cmds.WriteContent(
                page_id="page_b",
                content_profile="plain-markdown/v1",
                content="x",
                expected_revision="rev-999",
            ),
        )
    assert excinfo.value.code == "revision_conflict"


def test_write_content_profile_mismatch_is_rejected():
    model = fx.judgment_start()
    with pytest.raises(CommandRejected) as excinfo:
        apply(model, cmds.WriteContent(page_id="page_b", content_profile=PROFILE_RICH, content="正文"))
    assert excinfo.value.code == "usage_error"


def test_rename_page_keeps_identity():
    model = fx.judgment_start()
    new_model, _ = apply(model, cmds.RenamePage(page_id="page_b", title="新标题"))
    assert new_model.pages["page_b"].title == "新标题"
    assert new_model.pages["page_b"].page_id == "page_b"
    assert new_model.pages["page_b"].parent_id == model.pages["page_b"].parent_id


# ---------------------------------------------------------------------------
# PutFile / TransferFile / ReorderFileIds
# ---------------------------------------------------------------------------


def test_put_file_appends_to_owner_file_ids():
    model = fx.simple_space()
    new_model, receipt = apply(
        model,
        cmds.PutFile(owner_page_id="page_a", filename="a.md", media_type="text/markdown", size=3, sha256=fx.SHA),
    )
    file_id = receipt.affected["files"][0]
    assert new_model.files[file_id].owner_page_id == "page_a"
    assert new_model.pages["page_a"].file_ids == (file_id,)
    assert is_valid_space(new_model)


def test_put_file_update_keeps_position_and_identity():
    model = fx.simple_space()
    model, receipt = apply(
        model,
        cmds.PutFile(owner_page_id="page_a", filename="a.md", media_type="text/markdown", size=3, sha256=fx.SHA),
    )
    file_id = receipt.affected["files"][0]
    new_model, _ = apply(
        model,
        cmds.PutFile(
            owner_page_id="page_a",
            file_id=file_id,
            filename="a2.md",
            media_type="text/markdown",
            size=9,
            sha256=fx.SHA_ALT,
        ),
    )
    assert new_model.files[file_id].filename == "a2.md"
    assert new_model.files[file_id].sha256 == fx.SHA_ALT
    assert new_model.pages["page_a"].file_ids == (file_id,)


def test_put_file_cannot_change_owner_silently():
    model = fx.simple_space()
    model, receipt = apply(
        model,
        cmds.PutFile(owner_page_id="page_a", filename="a.md", media_type="text/markdown", size=3, sha256=fx.SHA),
    )
    model, created = apply(model, cmds.CreatePage(parent_id="page_root", title="B"))
    other_page = created.affected["pages"][0]
    with pytest.raises(CommandRejected) as excinfo:
        apply(
            model,
            cmds.PutFile(
                owner_page_id=other_page,
                file_id=receipt.affected["files"][0],
                filename="a.md",
                media_type="text/markdown",
                size=3,
                sha256=fx.SHA,
            ),
        )
    assert excinfo.value.code == "usage_error"


def test_transfer_file_maintains_both_owners():
    model = fx.simple_space()
    model, created = apply(model, cmds.CreatePage(parent_id="page_root", title="B"))
    other_page = created.affected["pages"][0]
    model, receipt = apply(
        model,
        cmds.PutFile(owner_page_id="page_a", filename="a.md", media_type="text/markdown", size=3, sha256=fx.SHA),
    )
    file_id = receipt.affected["files"][0]
    new_model, _ = apply(model, cmds.TransferFile(file_id=file_id, new_owner_page_id=other_page))
    assert new_model.files[file_id].owner_page_id == other_page
    assert new_model.pages["page_a"].file_ids == ()
    assert new_model.pages[other_page].file_ids == (file_id,)
    assert is_valid_space(new_model)


def test_reorder_file_ids_requires_complete_set():
    model = fx.simple_space()
    ids = fresh_ids()
    for name, sha in (("a.md", fx.SHA), ("b.md", fx.SHA_ALT)):
        model, _ = apply(
            model,
            cmds.PutFile(owner_page_id="page_a", filename=name, media_type="text/markdown", size=1, sha256=sha),
            ids=ids,
        )
    first, second = model.pages["page_a"].file_ids
    assert first != second
    new_model, _ = apply(model, cmds.ReorderFileIds(page_id="page_a", file_ids=(second, first)))
    assert new_model.pages["page_a"].file_ids == (second, first)
    with pytest.raises(CommandRejected) as excinfo:
        apply(model, cmds.ReorderFileIds(page_id="page_a", file_ids=(first,)))
    assert excinfo.value.code == "invalid_tree"


# ---------------------------------------------------------------------------
# PromoteFile / ProjectPage（契约 §6）
# ---------------------------------------------------------------------------


def test_promote_file_creates_new_page_and_keeps_file():
    model = fx.simple_space()
    model, receipt = apply(
        model,
        cmds.PutFile(owner_page_id="page_a", filename="report.md", media_type="text/markdown", size=3, sha256=fx.SHA),
    )
    file_id = receipt.affected["files"][0]
    new_model, promote = apply(
        model,
        cmds.PromoteFile(file_id=file_id, title="报告", parent_id="page_root", content="正文"),
    )
    page_id = promote.affected["pages"][0]
    assert page_id != file_id
    assert new_model.pages[page_id].parent_id == "page_root"
    assert new_model.pages[page_id].content == "正文"
    assert file_id in new_model.files  # 原 File 默认保留
    assert is_valid_space(new_model)


def test_promote_file_cannot_drop_referenced_file():
    model = fx.simple_space()
    model, receipt = apply(
        model,
        cmds.PutFile(owner_page_id="page_a", filename="report.md", media_type="text/markdown", size=3, sha256=fx.SHA),
    )
    file_id = receipt.affected["files"][0]
    model, _ = apply(model, cmds.AddRelation(source="page:page_a", target=f"file:{file_id}", type="references"))
    with pytest.raises(CommandRejected) as excinfo:
        apply(
            model,
            cmds.PromoteFile(file_id=file_id, title="报告", parent_id="page_root", keep_file=False),
        )
    # 与 RemoveFileFromPage/RemovePage 的引用保护共用同一码（终修轮 C3 统一口径）
    assert excinfo.value.code == "invalid_tree"
    assert file_id in model.files


def test_project_page_records_source_and_sha256():
    model = fx.judgment_start()
    new_model, receipt = apply(model, cmds.ProjectPage(page_id="page_b", format="markdown"))
    file_id = receipt.affected["files"][0]
    record = new_model.files[file_id]
    assert record.owner_page_id == "page_b"
    assert record.source_page_id == "page_b"
    assert record.source_revision == "rev-1"
    assert record.size == len("结论：支持".encode("utf-8"))
    assert new_model.pages["page_b"].content == "结论：支持"  # 投影不改变正文
    assert is_valid_space(new_model)


def test_project_page_unsupported_format_is_capability_error():
    model = fx.judgment_start()
    with pytest.raises(CommandRejected) as excinfo:
        apply(model, cmds.ProjectPage(page_id="page_b", format="docx"))
    assert excinfo.value.code == "capability_unsupported"


# ---------------------------------------------------------------------------
# Relation / Alias
# ---------------------------------------------------------------------------


def test_add_relation_rejects_duplicate_id():
    model = fx.judgment_start()
    model, receipt = apply(
        model, cmds.AddRelation(source="page:page_root", target="page:page_b", type="navigation_entry")
    )
    relation_id = receipt.affected["relations"][0]
    with pytest.raises(CommandRejected) as excinfo:
        apply(
            model,
            cmds.AddRelation(
                source="page:page_root", target="page:page_c", type="navigation_entry", relation_id=relation_id
            ),
        )
    assert excinfo.value.code == "duplicate_id"


def test_remove_relation_keeps_target_object():
    model = fx.judgment_start()
    model, receipt = apply(
        model, cmds.AddRelation(source="page:page_a", target="page:page_b", type="navigation_entry")
    )
    relation_id = receipt.affected["relations"][0]
    new_model, _ = apply(model, cmds.RemoveRelation(relation_id=relation_id))
    assert new_model.relation(relation_id) is None
    assert "page_b" in new_model.pages  # 删关系不删目标
    assert new_model.pages["page_b"].parent_id == "page_a"  # 归属不变


def test_remove_missing_relation_is_rejected():
    model = fx.judgment_start()
    with pytest.raises(CommandRejected) as excinfo:
        apply(model, cmds.RemoveRelation(relation_id="rel_missing"))
    assert excinfo.value.code == "unresolved_reference"


def test_add_alias_conflict_is_rejected():
    model = fx.simple_space()
    model, _ = apply(model, cmds.AddAlias(scope=fx.SPACE_ID, alias="旧名", target="page:page_a"))
    with pytest.raises(CommandRejected) as excinfo:
        apply(model, cmds.AddAlias(scope=fx.SPACE_ID, alias="旧名", target="page:page_root"))
    assert excinfo.value.code == "alias_conflict"


def test_remove_alias():
    model = fx.simple_space()
    model, _ = apply(model, cmds.AddAlias(scope=fx.SPACE_ID, alias="旧名", target="page:page_a"))
    new_model, _ = apply(model, cmds.RemoveAlias(scope=fx.SPACE_ID, alias="旧名"))
    assert new_model.aliases == ()
    with pytest.raises(CommandRejected) as excinfo:
        apply(new_model, cmds.RemoveAlias(scope=fx.SPACE_ID, alias="旧名"))
    assert excinfo.value.code == "unresolved_reference"


# ---------------------------------------------------------------------------
# RemovePage（显式叶子删除，无隐式递归）
# ---------------------------------------------------------------------------


def test_remove_page_with_children_is_rejected():
    model = fx.judgment_start()
    with pytest.raises(CommandRejected) as excinfo:
        apply(model, cmds.RemovePage(page_id="page_a"))
    assert excinfo.value.code == "invalid_tree"


def test_remove_page_with_files_is_rejected():
    model = fx.simple_space()
    model, receipt = apply(
        model,
        cmds.PutFile(owner_page_id="page_a", filename="a.md", media_type="text/markdown", size=3, sha256=fx.SHA),
    )
    with pytest.raises(CommandRejected) as excinfo:
        apply(model, cmds.RemovePage(page_id="page_a"))
    assert excinfo.value.code == "invalid_tree"


def test_remove_leaf_page_cleans_outbound_relations():
    model = fx.simple_space()
    model, created = apply(model, cmds.CreatePage(parent_id="page_a", title="叶子"))
    leaf = created.affected["pages"][0]
    model, receipt = apply(
        model, cmds.AddRelation(source=f"page:{leaf}", target="page:page_root", type="references")
    )
    relation_id = receipt.affected["relations"][0]
    new_model, _ = apply(model, cmds.RemovePage(page_id=leaf))
    assert leaf not in new_model.pages
    assert new_model.relation(relation_id) is None
    assert is_valid_space(new_model)


def test_remove_page_referenced_by_others_is_rejected():
    model = fx.simple_space()
    model, created = apply(model, cmds.CreatePage(parent_id="page_a", title="叶子"))
    leaf = created.affected["pages"][0]
    model, _ = apply(model, cmds.AddRelation(source="page:page_root", target=f"page:{leaf}", type="references"))
    with pytest.raises(CommandRejected) as excinfo:
        apply(model, cmds.RemovePage(page_id=leaf))
    assert excinfo.value.code == "invalid_tree"


# ---------------------------------------------------------------------------
# 不可变更新 / order 耗尽
# ---------------------------------------------------------------------------


def test_apply_command_does_not_mutate_input_model():
    model = fx.judgment_start()
    before = fx.full_wiki(model)
    apply(model, cmds.MovePage(page_id="page_b", new_parent_id="page_c"))
    apply(model, cmds.RenamePage(page_id="page_b", title="改"))
    apply(model, cmds.WriteContent(page_id="page_b", content_profile="plain-markdown/v1", content="改"))
    assert fx.full_wiki(model) == before


def test_order_exhausted_when_tail_is_full():
    pages = [
        fx.page("page_root", None, "000000"),
        fx.page("page_a", "page_root", order_module.ORDER_MAX),
    ]
    model = fx.space(pages, "page_root")
    with pytest.raises(CommandRejected) as excinfo:
        apply(model, cmds.CreatePage(parent_id="page_root", title="追加"))
    assert excinfo.value.code == "order_exhausted"
    assert excinfo.value.hints  # 提示先重编号


def test_order_insert_between_siblings_uses_gap():
    model = fx.simple_space()
    ids = fresh_ids()
    model, _ = apply(model, cmds.CreatePage(parent_id="page_root", order="002000", title="B"), ids=ids)
    with_gap, _ = apply(model, cmds.CreatePage(parent_id="page_root", order="001000", title="C"), ids=ids)
    assert [record.order for record in children(with_gap, "page_root")] == ["000000", "001000", "002000"]


def test_unknown_command_is_rejected():
    model = fx.simple_space()
    with pytest.raises(CommandRejected) as excinfo:
        apply(model, object())  # type: ignore[arg-type]
    assert excinfo.value.code == "usage_error"


def test_receipt_serializes():
    model = fx.simple_space()
    _, receipt = apply(model, cmds.RenamePage(page_id="page_a", title="x"))
    payload = receipt.to_dict()
    assert payload["status"] == "committed"
    assert payload["model_revision"] == receipt.model_revision
    assert payload["affected"]["pages"] == ["page_a"]


def test_commands_keep_space_valid_after_sequence():
    model = fx.judgment_start()
    ids = fresh_ids()
    revisions = revision_source(model)
    steps = [
        cmds.CreatePage(parent_id="page_root", title="D"),
        cmds.PutFile(owner_page_id="page_a", filename="a.md", media_type="text/markdown", size=1, sha256=fx.SHA),
        cmds.AddAlias(scope=fx.SPACE_ID, alias="旧B", target="page:page_b"),
        cmds.AddRelation(source="page:page_a", target="page:page_b", type="navigation_entry"),
        cmds.ProjectPage(page_id="page_c", format="markdown"),
    ]
    for step in steps:
        model, _ = cmds.apply_command(model, step, revisions=revisions, id_source=ids)
        assert validate_space(model) == [], step


# ---------------------------------------------------------------------------
# 终修轮 C1：RemovePage 入边判定（精确解析，不用前缀匹配）
# ---------------------------------------------------------------------------


def test_remove_page_rejects_inbound_reference_from_prefix_similar_page():
    """C1 复现：`page_ab → page_a` 的入边必须拦截（旧实现 startswith 前缀匹配漏判）。"""

    model = fx.space(
        [
            fx.page("page_root", None, "000000"),
            fx.page("page_a", "page_root", "000100"),
            fx.page("page_ab", "page_root", "000200"),
        ],
        "page_root",
        relations=[fx.relation("rel_1", "page:page_ab", "page:page_a", "references")],
    )
    with pytest.raises(CommandRejected) as excinfo:
        apply(model, cmds.RemovePage(page_id="page_a"))
    assert excinfo.value.code == "invalid_tree"
    assert "rel_1" in excinfo.value.message


def test_remove_page_rejects_self_reference():
    """C1：自环 page_a → page_a 也按入边拦截（旧实现把它当「出边」放行）。"""

    model = fx.space(
        [
            fx.page("page_root", None, "000000"),
            fx.page("page_a", "page_root", "000100"),
        ],
        "page_root",
        relations=[fx.relation("rel_self", "page:page_a", "page:page_a", "references")],
    )
    with pytest.raises(CommandRejected) as excinfo:
        apply(model, cmds.RemovePage(page_id="page_a"))
    assert excinfo.value.code == "invalid_tree"
    assert "rel_self" in excinfo.value.message


# ---------------------------------------------------------------------------
# 终修轮 C2：alias 冲突写入面与 invariants 同口径（Page.aliases 也占名）
# ---------------------------------------------------------------------------


def test_add_alias_conflicts_with_page_declared_alias():
    model = fx.space(
        [
            fx.page("page_root", None, "000000"),
            fx.page("page_a", "page_root", "000100", aliases=("旧名",)),
        ],
        "page_root",
    )
    with pytest.raises(CommandRejected) as excinfo:
        apply(model, cmds.AddAlias(scope=fx.SPACE_ID, alias="旧名", target="page:page_root"))
    assert excinfo.value.code == "alias_conflict"


def test_create_page_with_conflicting_alias_is_rejected():
    model = fx.space(
        [
            fx.page("page_root", None, "000000"),
            fx.page("page_a", "page_root", "000100", aliases=("旧名",)),
        ],
        "page_root",
    )
    with pytest.raises(CommandRejected) as excinfo:
        apply(model, cmds.CreatePage(parent_id="page_root", title="新页", aliases=("旧名",)))
    assert excinfo.value.code == "alias_conflict"


def test_create_page_with_free_alias_is_accepted():
    model = fx.space(
        [
            fx.page("page_root", None, "000000"),
            fx.page("page_a", "page_root", "000100", aliases=("旧名",)),
        ],
        "page_root",
    )
    new_model, receipt = apply(model, cmds.CreatePage(parent_id="page_root", title="新页", aliases=("新别名",)))
    created = receipt.affected["pages"][0]
    assert new_model.pages[created].aliases == ("新别名",)
    assert is_valid_space(new_model)


# ---------------------------------------------------------------------------
# 终修轮 C3-P2-3：RemoveFileFromPage + PromoteFile(keep_file=False) 走通
# ---------------------------------------------------------------------------


def _space_with_file():
    model = fx.simple_space()
    model, receipt = apply(
        model,
        cmds.PutFile(owner_page_id="page_a", filename="r.md", media_type="text/markdown", size=3, sha256=fx.SHA),
    )
    return model, receipt.affected["files"][0]


def test_remove_file_from_page_removes_member_and_file_record():
    model, file_id = _space_with_file()
    new_model, receipt = apply(model, cmds.RemoveFileFromPage(file_id=file_id))
    assert receipt.command == "remove_file_from_page"
    assert new_model.pages["page_a"].file_ids == ()
    assert file_id not in new_model.files  # 成员与 File 记录同时移除（不留悬挂）
    assert is_valid_space(new_model)
    with pytest.raises(CommandRejected) as excinfo:
        apply(new_model, cmds.RemoveFileFromPage(file_id=file_id))
    assert excinfo.value.code == "file_not_found"


def test_remove_file_from_page_rejects_referenced_file():
    model, file_id = _space_with_file()
    model, _ = apply(model, cmds.AddRelation(source="page:page_root", target=f"file:{file_id}", type="references"))
    with pytest.raises(CommandRejected) as excinfo:
        apply(model, cmds.RemoveFileFromPage(file_id=file_id))
    assert excinfo.value.code == "invalid_tree"
    assert file_id in model.files  # 拒绝时不产生任何副作用


def test_promote_file_keep_file_false_removes_file_without_prestep():
    """C3 复现：无任何引用时 keep_file=False 必须走通（旧实现死分支恒拒）。"""

    model, file_id = _space_with_file()
    new_model, receipt = apply(
        model, cmds.PromoteFile(file_id=file_id, title="报告", parent_id="page_root", keep_file=False)
    )
    page_id = receipt.affected["pages"][0]
    assert page_id in new_model.pages
    assert file_id not in new_model.files
    assert new_model.pages["page_a"].file_ids == ()
    assert is_valid_space(new_model)


# ---------------------------------------------------------------------------
# 终修轮 C3-P2-4：ReorderPages 真正重编号（order 逃生口）
# ---------------------------------------------------------------------------


def test_reorder_pages_renumbers_full_tail_then_append_works():
    model = fx.space(
        [fx.page("page_root", None, "000000"), fx.page("page_a", "page_root", "999999")], "page_root"
    )
    with pytest.raises(CommandRejected) as excinfo:
        apply(model, cmds.CreatePage(parent_id="page_root", title="追加"))
    assert excinfo.value.code == "order_exhausted"

    reordered, _ = apply(model, cmds.ReorderPages(parent_id="page_root", ordered_page_ids=("page_a",)))
    assert reordered.pages["page_a"].order == "000000"  # 重编号后间隙恢复
    appended, _ = apply(reordered, cmds.CreatePage(parent_id="page_root", title="追加"))
    assert len(children(appended, "page_root")) == 2
    assert is_valid_space(appended)


def test_reorder_pages_compresses_to_equidistant_but_keeps_order():
    model = fx.space(
        [
            fx.page("page_root", None, "000000"),
            fx.page("page_a", "page_root", "000000"),
            fx.page("page_b", "page_root", "500000"),
            fx.page("page_c", "page_root", "900000"),
        ],
        "page_root",
    )
    reordered, _ = apply(
        model, cmds.ReorderPages(parent_id="page_root", ordered_page_ids=("page_c", "page_a", "page_b"))
    )
    assert [record.page_id for record in children(reordered, "page_root")] == [
        "page_c",
        "page_a",
        "page_b",
    ]
    assert [record.order for record in children(reordered, "page_root")] == [
        "000000",
        "333333",
        "666666",
    ]


def test_reorder_renumber_keeps_identity_content_and_references():
    model = fx.judgment_start()
    model, _ = apply(model, cmds.AddRelation(source="page:page_a", target="page:page_b", type="references"))
    before_pages = {page_id: (record.title, record.content) for page_id, record in model.pages.items()}
    before_relations = tuple((item.relation_id, item.source, item.target) for item in model.relations)

    reordered, _ = apply(
        model, cmds.ReorderPages(parent_id="page_root", ordered_page_ids=("page_c", "page_a"))
    )

    assert set(reordered.pages) == set(model.pages)  # PageId 一个不变
    for page_id, (title, content) in before_pages.items():
        assert reordered.pages[page_id].title == title
        assert reordered.pages[page_id].content == content
    assert tuple((item.relation_id, item.source, item.target) for item in reordered.relations) == before_relations
    assert is_valid_space(reordered)


# ---------------------------------------------------------------------------
# 终修轮 C4：投影产物与用户附件可区分
# ---------------------------------------------------------------------------


def test_project_page_marks_record_as_projected():
    model = fx.judgment_start()
    new_model, receipt = apply(model, cmds.ProjectPage(page_id="page_b", format="markdown"))
    projected = new_model.files[receipt.affected["files"][0]]
    assert projected.projected is True
    assert projected.source_page_id == "page_b"


def test_uploaded_file_is_not_marked_projected():
    model, file_id = _space_with_file()
    assert model.files[file_id].projected is False
    assert "projected" not in model.files[file_id].to_dict()


# ---------------------------------------------------------------------------
# 核销轮 N1：projected 必须在文件更新/移交路径上存活（重建 FileRecord 时承接）
# ---------------------------------------------------------------------------


def test_projected_survives_put_file_update():
    model = fx.judgment_start()
    model, receipt = apply(model, cmds.ProjectPage(page_id="page_b", format="markdown"))
    file_id = receipt.affected["files"][0]
    assert model.files[file_id].projected is True

    updated, _ = apply(
        model,
        cmds.PutFile(
            owner_page_id="page_b",
            file_id=file_id,
            filename="rebuild.md",
            media_type="text/markdown",
            size=7,
            sha256=fx.SHA_ALT,
        ),
    )
    record = updated.files[file_id]
    assert record.projected is True, "更新字节不得把投影标记丢掉"
    assert record.source_page_id == "page_b"
    assert record.sha256 == fx.SHA_ALT
    assert updated.pages["page_b"].file_ids == (file_id,)


def test_projected_survives_transfer_file():
    model = fx.judgment_start()
    model, receipt = apply(model, cmds.ProjectPage(page_id="page_b", format="markdown"))
    file_id = receipt.affected["files"][0]
    assert model.pages["page_b"].file_ids == (file_id,)

    moved, _ = apply(model, cmds.TransferFile(file_id=file_id, new_owner_page_id="page_c"))
    record = moved.files[file_id]
    assert record.projected is True, "移交不得把投影标记丢掉"
    assert record.owner_page_id == "page_c"
    assert moved.pages["page_c"].file_ids == (file_id,)  # 新 owner 列出它
    assert moved.pages["page_b"].file_ids == ()
    assert is_valid_space(moved)
