"""契约 Snapshot §7 判例对账表：五行**逐行**转测试。

契约原表（每行三列：独立操作 / 对账必须检出 / 反例：以下结果不得通过）。本文件把每一行
拆成「正向断言（必须检出）」+「反例断言（不得通过）」，并且**每行都断言三维分项结论**
（书架 / 内容与文件 / 承诺元信息）而不是只看一个哈希——这正是 §7 末段
「不可只看一个 tree_hash」的落法。

起点统一用 01 §2.2 的书架定义（`wikifx.judgment_start`）：根 R 的子页依次 A、C；B 是 A
的子页；C 的正文引用 B；B 的正文结论为「支持」。
"""

from __future__ import annotations

import snapfix
import wikifx as fx

from arca_wiki.core.content import ast
from arca_wiki.core.content.relation import NAVIGATION_ENTRY
from arca_wiki.core.space import commands as cmds
from arca_wiki.snapshot import diff


def apply(model, command):
    return cmds.apply_command(
        model, command, revisions=cmds.revision_sequence_for(model), id_source=cmds.SequenceIdSource()
    )[0]


def dims(result) -> dict[str, str]:
    return dict(result.dimensions)


def kinds(entries) -> list[str]:
    return [entry["kind"] for entry in entries]


def link_targets(page) -> list[str]:
    assert isinstance(page.content, ast.Document)
    return list(ast.link_targets(page.content))


# ---------------------------------------------------------------------------
# 第 1 行：B 从 A 移到 C
#   「归属边 A→B 被 C→B 替代；C 的正文引用 C→B 仍存在」
#   反例：「认为 C→B 已存在而漏掉新的包含关系，或因移动创建新 B」
# ---------------------------------------------------------------------------


def test_row1_move_b_under_c_is_a_shelf_difference():
    before = fx.judgment_start()
    after = apply(before, cmds.MovePage(page_id="page_b", new_parent_id="page_c"))
    result = diff(snapfix.snap(before), snapfix.snap(after))

    # 三维分项：只有书架变
    assert dims(result) == {"shelf": "different", "content_files": "equal", "metadata": "equal"}
    assert result.overall == "different" and result.equivalent is False

    # 必须检出：归属边被替换（parent_changed），且是 A→C
    assert kinds(result.structure_diff) == ["parent_changed"]
    entry = result.structure_diff[0]
    assert (entry["page_id"], entry["before"], entry["after"]) == ("page_b", "page_a", "page_c")


def test_row1_reference_survives_the_move_so_content_is_equal():
    """C 的正文引用 C→B 仍在——移动改归属不改引用，所以内容维必须相等。"""

    before = fx.judgment_start()
    after = apply(before, cmds.MovePage(page_id="page_b", new_parent_id="page_c"))
    assert link_targets(after.pages["page_c"]) == ["page:page_b"]
    result = diff(snapfix.snap(before), snapfix.snap(after))
    assert result.content_diff == ()
    assert result.file_diff == ()


def test_row1_anti_example_containment_is_not_read_off_relations():
    """反例 1：C→B 的引用不该被当成「包含关系已存在」而漏报。"""

    before = fx.judgment_start()
    after = apply(before, cmds.MovePage(page_id="page_b", new_parent_id="page_c"))
    result = diff(snapfix.snap(before), snapfix.snap(after))
    # 引用（Relation/正文链接）与包含（parent_id）是两件事：relation 维没有变化，
    # 但书架仍然因为 parent_changed 判不同。
    assert result.relation_diff == ()
    assert result.differed("shelf")


def test_row1_anti_example_move_must_not_create_a_new_page():
    """反例 2：移动不得因「新建 B」而通过。"""

    before = fx.judgment_start()
    after = apply(before, cmds.MovePage(page_id="page_b", new_parent_id="page_c"))
    result = diff(snapfix.snap(before), snapfix.snap(after))
    assert "page_added" not in kinds(result.structure_diff)
    assert "page_removed" not in kinds(result.structure_diff)


# ---------------------------------------------------------------------------
# 第 2 行：在 A 下新增指向 B 的入口，再仅移除该入口
#   「中间态多出独立导航关系；撤销后恢复原书架」
#   反例：「中间态无差异，或撤销导致 B/原有归属消失」
# ---------------------------------------------------------------------------


def test_row2_navigation_entry_is_a_shelf_difference_in_the_middle_state():
    before = fx.judgment_start()
    with_entry = apply(
        before,
        cmds.AddRelation(source="page:page_a", target="page:page_b", type=NAVIGATION_ENTRY, relation_id="rel_entry"),
    )
    result = diff(snapfix.snap(before), snapfix.snap(with_entry))

    assert dims(result) == {"shelf": "different", "content_files": "equal", "metadata": "equal"}
    assert kinds(result.relation_diff) == ["relation_added"]
    assert result.relation_diff[0]["relation_id"] == "rel_entry"
    assert result.overall == "different"


def test_row2_removing_the_entry_restores_the_shelf():
    before = fx.judgment_start()
    with_entry = apply(
        before,
        cmds.AddRelation(source="page:page_a", target="page:page_b", type=NAVIGATION_ENTRY, relation_id="rel_entry"),
    )
    restored = apply(with_entry, cmds.RemoveRelation(relation_id="rel_entry"))
    result = diff(snapfix.snap(before), snapfix.snap(restored))

    assert dims(result) == {"shelf": "equal", "content_files": "equal", "metadata": "equal"}
    assert result.equivalent is True
    assert result.semantic_hash_a == result.semantic_hash_b


def test_row2_anti_example_middle_state_must_not_look_identical():
    before = fx.judgment_start()
    with_entry = apply(
        before,
        cmds.AddRelation(source="page:page_a", target="page:page_b", type=NAVIGATION_ENTRY, relation_id="rel_entry_2"),
    )
    result = diff(snapfix.snap(before), snapfix.snap(with_entry))
    assert result.overall != "equal"
    assert result.structure_diff or result.relation_diff


def test_row2_anti_example_undo_must_not_drop_b_or_containment():
    before = fx.judgment_start()
    with_entry = apply(
        before,
        cmds.AddRelation(source="page:page_a", target="page:page_b", type=NAVIGATION_ENTRY, relation_id="rel_entry"),
    )
    restored = apply(with_entry, cmds.RemoveRelation(relation_id="rel_entry"))
    # 撤销只回滚入口：B 还在、归属还是 A
    assert "page_b" in restored.pages
    assert restored.pages["page_b"].parent_id == "page_a"
    assert "page_removed" not in kinds(diff(snapfix.snap(before), snapfix.snap(restored)).structure_diff)


# ---------------------------------------------------------------------------
# 第 3 行：B 的结论反转
#   「书架相同，正文不同，整体不同」
#   反例：「用结构/File 哈希相等证明完整 Wiki 相同」
# ---------------------------------------------------------------------------


def test_row3_conclusion_reversal_is_a_content_difference_only():
    before = fx.judgment_start()
    after = apply(before, cmds.WriteContent(page_id="page_b", content_profile="plain-markdown/v1", content="结论：反对"))
    result = diff(snapfix.snap(before), snapfix.snap(after))

    assert dims(result) == {"shelf": "equal", "content_files": "different", "metadata": "equal"}
    assert kinds(result.content_diff) == ["content_changed"]
    assert result.content_diff[0]["page_id"] == "page_b"
    assert result.overall == "different"


def test_row3_anti_example_structure_and_file_hash_equality_is_not_enough():
    """反例：书架（结构）与 File 都没变，但整体必须不同。"""

    before = fx.judgment_start()
    after = apply(before, cmds.WriteContent(page_id="page_b", content_profile="plain-markdown/v1", content="结论：反对"))
    result = diff(snapfix.snap(before), snapfix.snap(after))
    assert result.structure_diff == ()
    assert result.file_diff == ()
    assert result.relation_diff == ()
    assert result.equivalent is False
    assert result.semantic_hash_a != result.semantic_hash_b


# ---------------------------------------------------------------------------
# 第 4 行：同级排序键重编号但先后不变
#   「书架相同；若仅互换先后则书架不同」
#   反例：「直接按排序键字节判语义变化」
# ---------------------------------------------------------------------------


def _ordered_space(orders: tuple[str, str]):
    return fx.space(
        [
            fx.page("page_root", None, "000000", "R"),
            fx.page("page_a", "page_root", orders[0], "A"),
            fx.page("page_c", "page_root", orders[1], "C"),
        ]
    )


def test_row4_renumbering_with_same_sequence_keeps_shelf_equal():
    base = _ordered_space(("000000", "000010"))
    renumbered = _ordered_space(("102400", "204800"))
    left, right = snapfix.snap(base), snapfix.snap(renumbered)
    result = diff(left, right)

    assert dims(result) == {"shelf": "equal", "content_files": "equal", "metadata": "equal"}
    assert result.equivalent is True
    assert left.semantic_hash == right.semantic_hash


def test_row4_anti_example_literal_order_bytes_must_not_decide():
    base = _ordered_space(("000000", "000010"))
    renumbered = _ordered_space(("102400", "204800"))
    left, right = snapfix.snap(base), snapfix.snap(renumbered)
    literal_orders = [
        [entry["order"] for entry in doc.semantics["pages"] if entry["page_id"] != "page_root"]
        for doc in (left, right)
    ]
    assert literal_orders[0] != literal_orders[1]  # 字面值确实不同
    assert diff(left, right).overall == "equal"  # 但语义相同


def test_row4_swapping_siblings_is_a_shelf_difference():
    base = _ordered_space(("000000", "000010"))
    swapped = _ordered_space(("000010", "000000"))
    result = diff(snapfix.snap(base), snapfix.snap(swapped))

    assert dims(result) == {"shelf": "different", "content_files": "equal", "metadata": "equal"}
    assert set(kinds(result.structure_diff)) == {"sibling_order_changed"}
    ranks = sorted((entry["page_id"], entry["before_rank"], entry["after_rank"]) for entry in result.structure_diff)
    assert ranks == [("page_a", 0, 1), ("page_c", 1, 0)]


# ---------------------------------------------------------------------------
# 第 5 行：保留正文与结构但丢弃已承诺的旧别名
#   「元信息不同；旧名解析不再成立」
#   反例：「忽略别名仍报整体等价」
# ---------------------------------------------------------------------------


def test_row5_dropping_a_promised_alias_is_a_metadata_difference():
    with_alias = fx.space(
        [fx.page("page_root", None, "000000", "R"), fx.page("page_a", "page_root", "000000", "A")],
        aliases=(fx.alias(fx.SPACE_ID, "old-a", "page:page_a"),),
    )
    without_alias = fx.space(
        [fx.page("page_root", None, "000000", "R"), fx.page("page_a", "page_root", "000000", "A")]
    )
    result = diff(snapfix.snap(with_alias), snapfix.snap(without_alias))

    assert dims(result) == {"shelf": "equal", "content_files": "equal", "metadata": "different"}
    assert kinds(result.metadata_diff) == ["alias_removed"]
    assert result.metadata_diff[0]["alias"] == "old-a"
    assert result.overall == "different"


def test_row5_anti_example_alias_loss_must_not_be_reported_equal():
    with_alias = fx.space(
        [fx.page("page_root", None, "000000", "R"), fx.page("page_a", "page_root", "000000", "A")],
        aliases=(fx.alias(fx.SPACE_ID, "old-a", "page:page_a"),),
    )
    dropped = apply(with_alias, cmds.RemoveAlias(scope=fx.SPACE_ID, alias="old-a"))
    result = diff(snapfix.snap(with_alias), snapfix.snap(dropped))
    assert result.equivalent is False
    # 旧名解析不再成立：别名表里已经没有它
    assert all(entry["alias"] != "old-a" for entry in snapfix.snap(dropped).semantics["aliases"])
    assert any(entry["alias"] == "old-a" for entry in snapfix.snap(with_alias).semantics["aliases"])


def test_row5_page_scope_alias_drop_is_also_detected():
    with_alias = fx.space(
        [fx.page("page_root", None, "000000", "R"), fx.page("page_a", "page_root", "000000", "A", aliases=("旧名",))]
    )
    dropped = fx.space([fx.page("page_root", None, "000000", "R"), fx.page("page_a", "page_root", "000000", "A")])
    result = diff(snapfix.snap(with_alias), snapfix.snap(dropped))
    assert result.differed("metadata")
    assert kinds(result.metadata_diff) == ["alias_removed"]
    assert result.metadata_diff[0]["scope"] == fx.SPACE_ID


# ---------------------------------------------------------------------------
# 契约 §5 往返（P2-4 裁定后的证明范围）
#   - profile 不变的空间：往返两段都必须 equivalent；
#   - plain→rich 升级：预期能力升级，声明下 equivalent（不算元信息差异）。
# ---------------------------------------------------------------------------


def roundtrip(model):
    """`export → import(重建) → export` 的第二段（本批只做语义还原）。"""

    from arca_wiki.snapshot import model_from_semantics

    first = snapfix.snap(model)
    restored = model_from_semantics(first.semantics)
    second = snapfix.snap(restored)
    return first, second, restored


def test_section5_roundtrip_of_rich_space_is_equivalent_and_hash_stable():
    first, second, _ = roundtrip(snapfix.shelf_space())
    result = diff(first, second)
    assert result.equivalent is True
    assert dims(result) == {"shelf": "equal", "content_files": "equal", "metadata": "equal"}
    assert first.semantic_hash == second.semantic_hash


def test_section5_roundtrip_of_plain_space_is_equivalent_as_expected_upgrade():
    model = fx.space(
        [
            fx.page("page_root", None, "000000", "R", "根页"),
            fx.page("page_a", "page_root", "000000", "A", "# 标题\n\n正文"),
        ]
    )
    first, second, restored = roundtrip(model)
    result = diff(first, second)
    assert restored.pages["page_a"].content_profile == "rich-block/v1"  # 能力升级可见
    assert result.equivalent is True
    assert result.overall == "equal"
    assert result.metadata_diff == ()
    assert [entry["kind"] for entry in result.expected_degradations] == [
        "content_profile_upgrade",
        "content_profile_upgrade",
    ]
    assert first.semantic_hash != second.semantic_hash  # profile 是承诺能力，哈希如实不同
