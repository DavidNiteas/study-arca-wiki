"""01 §2.2 三个最小判例（纯 core 语义版）。

共同起点：根 R 的子页依次为 A、C；B 是 A 的子页；C 的正文引用 B；B 的正文结论为「支持」。
三个判例各自从起点出发，互不依赖。

判定口径（01 §2.2 末段）：书架等价 = 对象可一一对应 + 根 + 对象类型 +
关系类型/方向/端点 + 承诺的顺序；完整 Wiki 等价还要比内容与文件元信息。
"""

from __future__ import annotations

import wikifx as fx

from arca_wiki.core.content import ast
from arca_wiki.core.content.relation import NAVIGATION_ENTRY
from arca_wiki.core.space import commands as cmds
from arca_wiki.core.space.invariants import is_valid_space
from arca_wiki.core.space.model import children


def apply(model, command):
    return cmds.apply_command(
        model, command, revisions=cmds.revision_sequence_for(model), id_source=cmds.SequenceIdSource()
    )


def link_targets(page) -> list[str]:
    assert isinstance(page.content, ast.Document)
    return list(ast.link_targets(page.content))


# ---------------------------------------------------------------------------
# 判例 1：把 B 移到 C 下
# ---------------------------------------------------------------------------


def test_case1_starting_point_is_valid():
    model = fx.judgment_start()
    assert is_valid_space(model)
    assert [record.page_id for record in children(model, "page_root")] == ["page_a", "page_c"]
    assert [record.page_id for record in children(model, "page_a")] == ["page_b"]


def test_case1_move_b_under_c_keeps_identity_and_reference():
    before = fx.judgment_start()
    after, _ = apply(before, cmds.MovePage(page_id="page_b", new_parent_id="page_c"))

    # A 包含 B 消失，C 包含 B 出现
    assert children(after, "page_a") == ()
    assert [record.page_id for record in children(after, "page_c")] == ["page_b"]

    # B 仍是原页：身份、标题、正文结论都没变
    assert after.pages["page_b"].page_id == before.pages["page_b"].page_id
    assert after.pages["page_b"].title == before.pages["page_b"].title
    assert after.pages["page_b"].content == "结论：支持"

    # C 的正文引用仍指向 B
    assert link_targets(after.pages["page_c"]) == ["page:page_b"]

    # 包含与引用同时成立，且没有被合并成同一条事实
    assert after.pages["page_b"].parent_id == "page_c"  # 归属（parent_id）
    assert "page:page_b" in link_targets(after.pages["page_c"])  # 引用（正文链接）
    assert after.relations == before.relations == ()  # 引用未被写成第二份 Relation
    assert is_valid_space(after)


def test_case1_containment_is_not_derived_from_reference():
    """不能沿任意引用推断父子：C 引用 B 不代表 B 归 C。"""

    before = fx.judgment_start()
    assert before.pages["page_b"].parent_id == "page_a"
    assert "page:page_b" in link_targets(before.pages["page_c"])


# ---------------------------------------------------------------------------
# 判例 2：在 A 下增加一个指向 B 的入口
# ---------------------------------------------------------------------------


def test_case2_navigation_entry_does_not_create_page_or_parent():
    before = fx.judgment_start()
    after, receipt = apply(
        before,
        cmds.AddRelation(
            source="page:page_a", target="page:page_b", type=NAVIGATION_ENTRY, relation_id="rel_entry"
        ),
    )

    assert len(after.pages) == len(before.pages)  # 不新建 B
    assert after.pages["page_b"].parent_id == "page_a"  # 不加父页、不改归属
    assert [record.page_id for record in children(after, "page_a")] == ["page_b"]  # 原有的包含仍在
    assert any(record.relation_id == "rel_entry" for record in after.relations)
    assert receipt.affected["relations"] == ("rel_entry",)


def test_case2_removing_entry_restores_starting_point():
    before = fx.judgment_start()
    with_entry, _ = apply(
        before,
        cmds.AddRelation(
            source="page:page_a", target="page:page_b", type=NAVIGATION_ENTRY, relation_id="rel_entry"
        ),
    )
    restored, _ = apply(with_entry, cmds.RemoveRelation(relation_id="rel_entry"))

    assert fx.bookshelf(restored) == fx.bookshelf(before)
    assert fx.full_wiki(restored) == fx.full_wiki(before)
    assert "page_b" in restored.pages  # 移除入口不连 B 一起移除
    assert restored.pages["page_b"].parent_id == "page_a"


def test_case2_entries_are_distinguished_by_relation_id():
    """同处可并存多个入口：靠 relation_id 区分，删除只选定一个。"""

    before = fx.judgment_start()
    model, _ = apply(
        before,
        cmds.AddRelation(
            source="page:page_a", target="page:page_b", type=NAVIGATION_ENTRY, relation_id="rel_entry_1"
        ),
    )
    model, _ = apply(
        model,
        cmds.AddRelation(
            source="page:page_a", target="page:page_b", type=NAVIGATION_ENTRY, relation_id="rel_entry_2"
        ),
    )
    assert len(model.relations) == 2
    trimmed, _ = apply(model, cmds.RemoveRelation(relation_id="rel_entry_1"))
    assert [record.relation_id for record in trimmed.relations] == ["rel_entry_2"]
    assert trimmed.pages["page_b"].parent_id == "page_a"


# ---------------------------------------------------------------------------
# 判例 3：B 的正文结论改写
# ---------------------------------------------------------------------------


def test_case3_content_change_keeps_bookshelf_identical():
    before = fx.judgment_start()
    after, _ = apply(
        before,
        cmds.WriteContent(
            page_id="page_b", content_profile="plain-markdown/v1", content="结论：不支持"
        ),
    )

    assert after.pages["page_b"].content == "结论：不支持"
    # 对象、结构关系与同级次序全部不变
    assert fx.bookshelf(after) == fx.bookshelf(before)
    for page_id in before.pages:
        assert after.pages[page_id].page_id == before.pages[page_id].page_id
        assert after.pages[page_id].parent_id == before.pages[page_id].parent_id
        assert after.pages[page_id].order == before.pages[page_id].order
        assert after.pages[page_id].file_ids == before.pages[page_id].file_ids


def test_case3_full_wiki_differs_and_revision_moves():
    before = fx.judgment_start()
    after, _ = apply(
        before,
        cmds.WriteContent(
            page_id="page_b", content_profile="plain-markdown/v1", content="结论：不支持"
        ),
    )
    assert fx.full_wiki(after) != fx.full_wiki(before)  # 完整 Wiki 不同
    assert after.pages["page_b"].revision != before.pages["page_b"].revision
    assert is_valid_space(after)


def test_case3_rich_content_rewrite_keeps_structure():
    before = fx.judgment_start()
    document = ast.Document((ast.Paragraph((ast.Text(text="结论：不支持"),), block_id="b_new"),))
    after, _ = apply(
        before,
        cmds.WriteContent(page_id="page_c", content_profile="rich-block/v1", content=document),
    )
    assert fx.bookshelf(after) == fx.bookshelf(before)
    assert after.pages["page_c"].content_profile == "rich-block/v1"
    assert is_valid_space(after)
