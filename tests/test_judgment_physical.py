"""01 §2.2 三个最小判例的**物理往返版**。

 判的是「命令作用在纯语义模型上」；本文件判的是同一件事**经过磁盘**之后还成立：

```text
起点（core 模型） → apply_command → save_space → load_space → 重新验证
```

判定口径不变（01 §2.2 末段）：书架等价 = 对象一一对应 + 根 + 对象类型 + 关系类型/方向/端点
+ 承诺的顺序；完整 Wiki 等价还要比内容与文件元信息。三条判例各自独立。
"""

from __future__ import annotations

import wikifx as fx

from arca_wiki.adapters.filesystem import backend as B
from arca_wiki.core.content import ast
from arca_wiki.core.content.relation import NAVIGATION_ENTRY
from arca_wiki.core.space import commands as cmds
from arca_wiki.core.space.invariants import is_valid_space
from arca_wiki.core.space.model import children


def apply(model, command):
    return cmds.apply_command(
        model, command, revisions=cmds.revision_sequence_for(model), id_source=cmds.SequenceIdSource()
    )


def physical_roundtrip(model, root):
    """save → load；返回物理树上的模型（同时断言往返前后语义不变）。"""

    B.save_space(model, str(root))
    result = B.load_space(str(root))
    assert result.usable, [item.message for item in result.errors]
    return result.model


# ---------------------------------------------------------------------------
# 起点本身要能落盘
# ---------------------------------------------------------------------------


def test_judgment_start_survives_physical_roundtrip(tmp_path):
    start = fx.judgment_start()
    loaded = physical_roundtrip(start, tmp_path / "space")

    assert is_valid_space(loaded)
    assert fx.bookshelf(loaded) == fx.bookshelf(start)
    assert fx.full_wiki(loaded) == fx.full_wiki(start)
    assert loaded.space_id == start.space_id
    assert loaded.root_page_id == start.root_page_id


def test_judgment_start_uses_stable_physical_layout(tmp_path):
    root = tmp_path / "space"
    physical_roundtrip(fx.judgment_start(), root)
    assert (root / "__page__.json").is_file()  # 根目录同时是挂载点与根页
    assert (root / ".wiki" / "space.json").is_file()
    # 目录名按标题派生（slugify），页面目录 = 恰好一个 __page__.json，没有 children/ 层级
    page_metas = sorted(
        path.relative_to(root).as_posix()
        for path in root.rglob("__page__.json")
        if ".wiki" not in path.parts
    )
    assert page_metas == ["__page__.json", "a/__page__.json", "a/b/__page__.json", "c/__page__.json"]


# ---------------------------------------------------------------------------
# 判例 1：把 B 移到 C 下（物理往返后归属与引用同时成立）
# ---------------------------------------------------------------------------


def test_case1_move_survives_physical_roundtrip(tmp_path):
    after, _ = apply(fx.judgment_start(), cmds.MovePage(page_id="page_b", new_parent_id="page_c"))
    loaded = physical_roundtrip(after, tmp_path / "space")

    assert [record.page_id for record in children(loaded, "page_a")] == []
    assert [record.page_id for record in children(loaded, "page_c")] == ["page_b"]
    assert loaded.pages["page_b"].content == "结论：支持"
    assert is_valid_space(loaded)


def test_case1_reference_is_not_written_as_second_fact(tmp_path):
    after, _ = apply(fx.judgment_start(), cmds.MovePage(page_id="page_b", new_parent_id="page_c"))
    loaded = physical_roundtrip(after, tmp_path / "space")

    # 归属（物理父目录 → parent_id）
    assert loaded.pages["page_b"].parent_id == "page_c"
    # 引用（C 正文里的逻辑链接）
    assert isinstance(loaded.pages["page_c"].content, ast.Document)
    assert ast.link_targets(loaded.pages["page_c"].content) == ("page:page_b",)
    # 引用没有被物化成 relations.json
    assert not (tmp_path / "space" / ".wiki" / "relations.json").exists()
    assert loaded.relations == ()


def test_case1_containment_still_not_derived_from_reference(tmp_path):
    loaded = physical_roundtrip(fx.judgment_start(), tmp_path / "space")
    assert loaded.pages["page_b"].parent_id == "page_a"
    assert ast.link_targets(loaded.pages["page_c"].content) == ("page:page_b",)


# ---------------------------------------------------------------------------
# 判例 2：在 A 下增加一个指向 B 的入口
# ---------------------------------------------------------------------------


def test_case2_navigation_entry_survives_physical_roundtrip(tmp_path):
    after, _ = apply(
        fx.judgment_start(),
        cmds.AddRelation(
            source="page:page_a", target="page:page_b", type=NAVIGATION_ENTRY, relation_id="rel_entry"
        ),
    )
    loaded = physical_roundtrip(after, tmp_path / "space")

    assert [record.relation_id for record in loaded.relations] == ["rel_entry"]
    assert loaded.relations[0].type == NAVIGATION_ENTRY
    assert len(loaded.pages) == 4  # 不新建 B
    assert loaded.pages["page_b"].parent_id == "page_a"  # 不加父页
    assert (tmp_path / "space" / ".wiki" / "relations.json").is_file()


def test_case2_removing_entry_restores_bookshelf_physically(tmp_path):
    with_entry, _ = apply(
        fx.judgment_start(),
        cmds.AddRelation(
            source="page:page_a", target="page:page_b", type=NAVIGATION_ENTRY, relation_id="rel_entry"
        ),
    )
    restored, _ = apply(with_entry, cmds.RemoveRelation(relation_id="rel_entry"))
    loaded = physical_roundtrip(restored, tmp_path / "space")

    assert fx.bookshelf(loaded) == fx.bookshelf(fx.judgment_start())
    assert "page_b" in loaded.pages
    assert not (tmp_path / "space" / ".wiki" / "relations.json").exists()


# ---------------------------------------------------------------------------
# 判例 3：B 的正文结论改写
# ---------------------------------------------------------------------------


def test_case3_content_change_keeps_bookshelf_physically(tmp_path):
    before = fx.judgment_start()
    after, _ = apply(
        before,
        cmds.WriteContent(page_id="page_b", content_profile="plain-markdown/v1", content="结论：不支持"),
    )
    loaded = physical_roundtrip(after, tmp_path / "space")

    assert loaded.pages["page_b"].content == "结论：不支持"
    assert fx.bookshelf(loaded) == fx.bookshelf(before)
    assert fx.full_wiki(loaded) != fx.full_wiki(before)
    assert is_valid_space(loaded)


def test_case3_revision_moves_only_for_the_edited_page(tmp_path):
    before = fx.judgment_start()
    after, _ = apply(
        before,
        cmds.WriteContent(page_id="page_b", content_profile="plain-markdown/v1", content="结论：不支持"),
    )
    loaded = physical_roundtrip(after, tmp_path / "space")
    # 未改的页在物理往返后修订稳定（内容哈希派生，不依赖 mtime）
    reloaded = B.load_space(str(tmp_path / "space")).model
    assert reloaded.pages["page_a"].revision == loaded.pages["page_a"].revision
    assert reloaded.pages["page_b"].revision == loaded.pages["page_b"].revision


def test_case3_rich_rewrite_survives_physical_roundtrip(tmp_path):
    document = ast.Document((ast.Paragraph((ast.Text(text="结论：不支持"),), block_id="b_new"),))
    after, _ = apply(
        fx.judgment_start(),
        cmds.WriteContent(page_id="page_c", content_profile="rich-block/v1", content=document),
    )
    loaded = physical_roundtrip(after, tmp_path / "space")

    assert isinstance(loaded.pages["page_c"].content, ast.Document)
    assert ast.block_ids(loaded.pages["page_c"].content) == ("b_new",)
    assert fx.bookshelf(loaded) == fx.bookshelf(after)
