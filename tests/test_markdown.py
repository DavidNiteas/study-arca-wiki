"""契约 BlockAST §5/§7：Plain↔Rich 受限子集转换（正例 + 降级诊断）。"""

from __future__ import annotations

from arca_wiki.core.content import ast


def only_block(text: str) -> ast.Block:
    result = ast.convert_markdown(text)
    assert len(result.document.blocks) == 1, result.document.blocks
    return result.document.blocks[0]


def kinds(result: ast.ConversionResult) -> list[str]:
    return [item.kind for item in result.degradations]


def test_heading_levels():
    for level in range(1, 7):
        result = ast.convert_markdown("#" * level + " 标题")
        block = result.document.blocks[0]
        assert isinstance(block, ast.Heading)
        assert block.level == level
        assert block.inlines == (ast.Text(text="标题"),)
        assert result.lossless


def test_heading_requires_space_after_hashes():
    block = only_block("#标题")
    assert isinstance(block, ast.Paragraph)


def test_paragraph_with_marks_and_code():
    result = ast.convert_markdown("a **b** *c* `d` ~~e~~")
    inlines = result.document.blocks[0].inlines
    assert inlines[1] == ast.Text(text="b", marks=("bold",))
    assert inlines[3] == ast.Text(text="c", marks=("italic",))
    assert inlines[5] == ast.Text(text="d", marks=("code",))
    assert inlines[7] == ast.Text(text="e", marks=("strikethrough",))
    assert result.lossless


def test_inline_link_keeps_target_separate_from_label():
    result = ast.convert_markdown("见 [目标](page:page_a)。")
    link = result.document.blocks[0].inlines[1]
    assert isinstance(link, ast.Link)
    assert link.target == "page:page_a"
    assert link.children == (ast.Text(text="目标"),)


def test_bullet_list_items_are_block_groups():
    result = ast.convert_markdown("- one\n- two")
    block = result.document.blocks[0]
    assert isinstance(block, ast.ListBlock)
    assert block.ordered is False
    assert len(block.items) == 2
    assert block.items[1][0].inlines == (ast.Text(text="two"),)


def test_ordered_list_records_start():
    block = only_block("3. three\n4. four")
    assert isinstance(block, ast.ListBlock)
    assert block.ordered is True
    assert block.start == 3
    assert len(block.items) == 2


def test_nested_list_is_structural_not_indented_text():
    block = only_block("- outer\n  - inner")
    assert isinstance(block, ast.ListBlock)
    inner = block.items[0][1]
    assert isinstance(inner, ast.ListBlock)
    assert len(inner.items) == 1


def test_two_list_kinds_separated_by_blank_line_are_two_blocks():
    result = ast.convert_markdown("- a\n- b\n\n1. c\n2. d")
    assert [block.kind for block in result.document.blocks] == ["list", "list"]
    assert result.lossless  # 空行分隔的另一种列表不是「混用标记」


def test_table_with_matching_columns():
    result = ast.convert_markdown("| a | b |\n| --- | --- |\n| 1 | 2 |")
    block = result.document.blocks[0]
    assert isinstance(block, ast.Table)
    assert block.header_rows == 1
    assert len(block.rows) == 2
    assert block.rows[1][1].blocks[0].inlines == (ast.Text(text="2"),)
    assert result.lossless


def test_fenced_code_keeps_language_and_text_verbatim():
    result = ast.convert_markdown("```python\nprint(1)\n<span>x</span>\n```")
    block = result.document.blocks[0]
    assert isinstance(block, ast.Code)
    assert block.language == "python"
    assert block.text == "print(1)\n<span>x</span>"
    assert result.lossless  # 代码内不解析标签，也不报 Raw HTML


def test_standalone_image_becomes_image_block():
    result = ast.convert_markdown("![谱图](file:file_1)")
    block = result.document.blocks[0]
    assert isinstance(block, ast.Image)
    assert (block.file_id, block.alt) == ("file_1", "谱图")
    assert result.lossless


def test_divider_and_blockquote():
    result = ast.convert_markdown("---\n\n> 引用")
    assert result.document.blocks[0].kind == "divider"
    quote = result.document.blocks[1]
    assert isinstance(quote, ast.Quote)
    assert quote.children[0].inlines == (ast.Text(text="引用"),)


def test_blank_line_separates_paragraphs():
    result = ast.convert_markdown("第一段\n\n第二段")
    assert len(result.document.blocks) == 2


def test_soft_line_break_is_preserved_as_hard_break():
    result = ast.convert_markdown("一行\n二行")
    inlines = result.document.blocks[0].inlines
    assert any(isinstance(item, ast.HardBreak) for item in inlines)
    assert ast.to_markdown(result.document).text == "一行  \n二行"


def test_raw_html_goes_to_degradations_and_text_is_kept():
    result = ast.convert_markdown("<div>raw</div>")
    assert "raw_html" in kinds(result)
    assert result.document.blocks[0].inlines == (ast.Text(text="<div>raw</div>"),)


def test_math_goes_to_degradations_and_text_is_kept():
    result = ast.convert_markdown("公式 $x^2$ 在此")
    assert "unsupported_math" in kinds(result)
    assert "x^2" in ast.to_markdown(result.document).text


def test_inline_image_is_degraded_not_dropped():
    result = ast.convert_markdown("文字 ![alt](file:file_1) 结尾")
    assert "inline_image_not_block" in kinds(result)
    inline_text = "".join(
        item.text for item in result.document.blocks[0].inlines if isinstance(item, ast.Text)
    )
    assert "![alt](file:file_1)" in inline_text


def test_image_with_non_file_target_is_degraded():
    result = ast.convert_markdown("![alt](https://example.com/x.png)")
    assert "image_target_not_file" in kinds(result)
    assert "https://example.com/x.png" in ast.to_markdown(result.document).text


def test_table_column_mismatch_is_degraded_and_text_preserved():
    result = ast.convert_markdown("| a | b |\n| --- | --- |\n| 1 |")
    assert "table_column_mismatch" in kinds(result)
    text = ast.to_markdown(result.document).text
    assert "a" in text and "b" in text


def test_unterminated_code_fence_is_reported():
    result = ast.convert_markdown("```\ncode\nmore")
    assert "unterminated_code_fence" in kinds(result)
    assert result.document.blocks[0].kind == "code"


def test_resolver_records_unresolved_references():
    result = ast.convert_markdown(
        "[a](page:page_a) [b](page:page_missing)",
        resolver=lambda ref: ref != "page:page_missing",
    )
    assert result.unresolved_references == ("page:page_missing",)


def test_conversion_result_shape_matches_contract():
    result = ast.convert_markdown("# 标题", source_revision="rev-7")
    payload = result.to_dict()
    assert payload["document"]["schema"] == "wiki-content/v1"
    assert payload["degradations"] == []
    assert payload["unresolved_references"] == []
    assert payload["source_revision"] == "rev-7"


def test_conversion_result_unpacks_to_three_parts():
    document, degradations, unresolved = ast.convert_markdown("# 标题")
    assert isinstance(document, ast.Document)
    assert degradations == ()
    assert unresolved == ()


def test_parsed_block_ids_are_transient_but_unique():
    result = ast.convert_markdown("# a\n\npara\n\n- item")
    ids = ast.block_ids(result.document)
    assert ids and len(set(ids)) == len(ids)


def test_markdown_roundtrip_for_declared_subset():
    source = """# 标题

段落 **粗体** 与 `代码`，见 [链接](page:page_a)。

- 第一项
- 第二项
  - 嵌套

1. 有序一
2. 有序二

| 列一 | 列二 |
| --- | --- |
| 1 | 2 |

```python
print(1)
```

![图](file:file_1)

---

> 引用
"""
    first = ast.convert_markdown(source)
    assert first.degradations == ()
    projected = ast.to_markdown(first.document)
    assert projected.degradations == ()
    second = ast.convert_markdown(projected.text)
    assert second.document == first.document


def test_to_markdown_reports_underline_as_not_expressible():
    document = ast.Document((ast.Paragraph((ast.Text(text="x", marks=("underline",)),)),))
    projection = ast.to_markdown(document)
    assert "mark_not_expressible" in [item.kind for item in projection.degradations]
    assert projection.text == "x"


def test_to_markdown_reports_math_and_media_loss():
    document = ast.Document(
        (
            ast.Math(format="latex", text="x^2"),
            ast.Audio(file_id="file_1"),
            ast.Video(file_id="file_2"),
            ast.FileBlock(file_id="file_3"),
        )
    )
    projection = ast.to_markdown(document)
    reported = [item.kind for item in projection.degradations]
    assert reported.count("unsupported_math") == 1
    assert reported.count("block_not_expressible") == 3
    assert projection.text == ""


def test_to_markdown_native_extension_uses_fallback_and_reports():
    document = ast.Document(
        (
            ast.NativeExtension(
                extension_type="feishu:unknown-block",
                payload={"raw": 1},
                fallback=(ast.Paragraph((ast.Text(text="替代展示"),)),),
            ),
        )
    )
    projection = ast.to_markdown(document)
    assert projection.text == "替代展示"
    assert "native_extension_projected" in [item.kind for item in projection.degradations]


def test_to_markdown_declines_inexpressible_table():
    table = ast.Table(
        rows=((ast.TableCell((ast.Paragraph((ast.Text(text="a"),)), ast.Paragraph((ast.Text(text="b"),)))),),),
        header_rows=1,
    )
    projection = ast.to_markdown(ast.Document((table,)))
    assert "table_not_expressible" in [item.kind for item in projection.degradations]


def test_empty_document_projects_to_empty_string():
    assert ast.to_markdown(ast.EMPTY_DOCUMENT).text == ""
    assert ast.to_markdown(ast.EMPTY_DOCUMENT).lossless


def test_special_characters_survive_roundtrip():
    result = ast.convert_markdown("a*b_c `d` [e](file:file_1)")
    projected = ast.to_markdown(result.document).text
    again = ast.convert_markdown(projected)
    assert again.document == result.document


# ---------------------------------------------------------------------------
# 终修轮 C5：声明外语法必须显式降级（否则 lossless 撒谎）
# 复现记录：修前 7 种语法 degradations 全为空、lossless=True。
# ---------------------------------------------------------------------------


def _degradation_text(result: ast.ConversionResult) -> str:
    return "\n".join(f"{item.kind}: {item.detail}" for item in result.degradations)


def test_task_list_syntax_is_degraded():
    result = ast.convert_markdown("- [ ] 未完成\n- [x] 完成")
    assert "task_list" in kinds(result)
    assert result.lossless is False
    assert "[ ]" in _degradation_text(result)


def test_footnote_definition_is_degraded():
    result = ast.convert_markdown("正文[^1]\n\n[^1]: 脚注内容")
    assert "footnote" in kinds(result)
    assert result.lossless is False
    assert "[^1]" in _degradation_text(result)


def test_frontmatter_block_is_degraded():
    result = ast.convert_markdown("---\ntitle: 文档\nupdated: 2026-01-01\n---\n\n正文")
    assert "frontmatter" in kinds(result)
    assert result.lossless is False
    assert "title:" in _degradation_text(result)


def test_block_math_is_degraded():
    result = ast.convert_markdown("$$\nG_{mol} = x\n$$")
    assert "block_math" in kinds(result)
    assert result.lossless is False
    assert "$$" in _degradation_text(result)


def test_setext_heading_is_degraded():
    result = ast.convert_markdown("标题文字\n===")
    assert "setext_heading" in kinds(result)
    assert result.lossless is False
    assert "===" in _degradation_text(result)


def test_indented_code_block_is_degraded():
    result = ast.convert_markdown("    code line")
    assert "indented_code" in kinds(result)
    assert result.lossless is False
    assert "code line" in _degradation_text(result)


def test_reference_style_link_is_degraded():
    result = ast.convert_markdown("见 [文档][ref]\n\n[ref]: https://example.com")
    assert "reference_link" in kinds(result)
    assert result.lossless is False
    assert "[ref]" in _degradation_text(result)
