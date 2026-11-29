"""契约 BlockAST §1–§4/§6：块模型、校验、规范化、序列化。"""

from __future__ import annotations

import wikifx as fx

from arca_wiki.core.content import ast


def test_empty_document_constant():
    assert ast.EMPTY_DOCUMENT.blocks == ()
    assert ast.document_to_dict(ast.EMPTY_DOCUMENT) == {"schema": "wiki-content/v1", "blocks": []}


def test_normalize_sorts_and_dedupes_marks():
    document = ast.Document(
        blocks=(ast.Paragraph((ast.Text(text="x", marks=("italic", "bold", "italic")),)),)
    )
    normalized = ast.normalize(document)
    assert normalized.blocks[0].inlines[0].marks == ("bold", "italic")


def test_normalize_does_not_trim_text():
    document = ast.Document(blocks=(ast.Paragraph((ast.Text(text="  留白  "),)),))
    assert ast.normalize(document).blocks[0].inlines[0].text == "  留白  "


def test_normalize_does_not_merge_adjacent_text_inlines():
    document = ast.Document(blocks=(ast.Paragraph((ast.Text(text="a"), ast.Text(text="b"))),))
    assert len(ast.normalize(document).blocks[0].inlines) == 2


def test_normalize_recurses_into_nested_structures():
    document = ast.Document(
        blocks=(
            ast.Quote(
                (
                    ast.ListBlock(
                        items=((ast.Paragraph((ast.Text(text="x", marks=("code", "bold")),)),),),
                    ),
                )
            ),
        )
    )
    inner = ast.normalize(document).blocks[0].children[0].items[0][0].inlines[0]
    assert inner.marks == ("bold", "code")


def test_normalize_returns_new_document():
    document = ast.Document(blocks=(ast.Paragraph((ast.Text(text="x", marks=("italic", "bold")),)),))
    normalized = ast.normalize(document)
    assert normalized is not document
    assert document.blocks[0].inlines[0].marks == ("italic", "bold")  # 入参未被改


def test_heading_level_range_is_validated():
    assert "invalid_heading_level" in fx.codes(ast.validate_document(ast.Document((ast.Heading(level=0),))))
    assert "invalid_heading_level" in fx.codes(ast.validate_document(ast.Document((ast.Heading(level=7),))))


def test_duplicate_block_ids_are_rejected_across_nesting():
    document = ast.Document(
        blocks=(
            ast.Paragraph(block_id="b1"),
            ast.Quote((ast.Paragraph(block_id="b1"),)),
        )
    )
    assert "duplicate_block_id" in fx.codes(ast.validate_document(document))


def test_table_must_be_rectangular():
    table = ast.Table(
        rows=(
            (ast.TableCell(), ast.TableCell()),
            (ast.TableCell(),),
        )
    )
    assert "table_not_rectangular" in fx.codes(ast.validate_document(ast.Document((table,))))


def test_media_blocks_require_file_id():
    for block in (ast.Image(), ast.Audio(), ast.Video(), ast.FileBlock()):
        assert "missing_file_id" in fx.codes(ast.validate_document(ast.Document((block,)))), block.kind


def test_unknown_mark_is_rejected():
    document = ast.Document((ast.Paragraph((ast.Text(text="x", marks=("blink",)),)),))
    assert "invalid_mark" in fx.codes(ast.validate_document(document))


def test_link_without_target_is_rejected():
    document = ast.Document((ast.Paragraph((ast.Link(target=""),)),))
    assert "empty_link_target" in fx.codes(ast.validate_document(document))


def test_math_requires_explicit_format():
    assert "invalid_math_format" in fx.codes(ast.validate_document(ast.Document((ast.Math(format=""),))))


def test_native_extension_requires_extension_type():
    block = ast.NativeExtension(extension_type="")
    assert "missing_extension_type" in fx.codes(ast.validate_document(ast.Document((block,))))


def test_serialization_omits_empty_optional_arrays():
    data = ast.document_to_dict(ast.Document((ast.Paragraph((ast.Text(text="x"),)),)))
    inline = data["blocks"][0]["inlines"][0]
    assert "marks" not in inline
    assert data["blocks"][0]["inlines"][0]["text"] == "x"
    assert "inlines" in data["blocks"][0]  # 语义数组永远保留


def test_serialization_keeps_non_empty_marks_sorted():
    data = ast.document_to_dict(
        ast.Document((ast.Paragraph((ast.Text(text="x", marks=("code", "bold")),)),))
    )
    assert data["blocks"][0]["inlines"][0]["marks"] == ["bold", "code"]


def _all_block_samples() -> list[ast.Block]:
    return [
        ast.Heading(level=2, inlines=(ast.Text(text="h"),), block_id="b1"),
        ast.Paragraph((ast.Text(text="p"),), block_id="b2"),
        ast.Quote((ast.Paragraph((ast.Text(text="q"),), block_id="b3"),), block_id="b4"),
        ast.Code(language="python", text="print(1)", block_id="b5"),
        ast.ListBlock(
            ordered=True,
            start=2,
            items=((ast.Paragraph((ast.Text(text="i"),), block_id="b6"),),),
            block_id="b7",
        ),
        ast.Table(
            rows=(
                (ast.TableCell((ast.Paragraph((ast.Text(text="h"),), block_id="b8"),)),),
                (ast.TableCell((ast.Paragraph((ast.Text(text="c"),), block_id="b9"),)),),
            ),
            header_rows=1,
            block_id="b10",
        ),
        ast.Image(file_id="file_1", alt="图", caption=(ast.Text(text="cap"),), block_id="b11"),
        ast.Audio(file_id="file_2", caption=(ast.Text(text="cap"),), block_id="b12"),
        ast.Video(file_id="file_3", poster_file_id="file_4", block_id="b13"),
        ast.FileBlock(file_id="file_5", caption=(ast.Text(text="cap"),), block_id="b14"),
        ast.Math(format="latex", text="x^2", display=True, block_id="b15"),
        ast.Divider(block_id="b16"),
        ast.NativeExtension(
            extension_type="feishu:unknown-block",
            native_version="1",
            payload={"token": "x"},
            fallback=(ast.Paragraph((ast.Text(text="fb"),), block_id="b17"),),
            block_id="b18",
        ),
    ]


def test_every_block_type_serializes_with_contract_type_name():
    samples = _all_block_samples()
    assert [block.kind for block in samples] == list(ast.BLOCK_TYPES)
    document = ast.Document(tuple(samples))
    data = ast.document_to_dict(document)
    assert [block["type"] for block in data["blocks"]] == list(ast.BLOCK_TYPES)


def test_document_roundtrips_through_dict():
    document = ast.Document(tuple(_all_block_samples()))
    again = ast.document_from_dict(ast.document_to_dict(document))
    assert again == ast.normalize(document)


def test_document_roundtrip_is_stable_after_normalize():
    document = ast.Document((ast.Paragraph((ast.Text(text="x", marks=("italic", "bold")),)),))
    payload = ast.document_to_dict(document)
    assert ast.document_to_dict(ast.document_from_dict(payload)) == payload


def test_from_dict_rejects_foreign_schema():
    try:
        ast.document_from_dict({"schema": "wiki-content/v2", "blocks": []})
    except ValueError as exc:
        assert "wiki-content/v1" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("schema 不匹配必须拒绝")


def test_block_and_file_queries():
    document = ast.Document(tuple(_all_block_samples()))
    ids = ast.block_ids(document)
    assert "b1" in ids and "b17" in ids
    assert ast.contains_block(document, "b17")
    assert not ast.contains_block(document, "nope")
    assert ast.file_ids_in_document(document) == ("file_1", "file_2", "file_3", "file_4", "file_5")


def test_ast_does_not_carry_physical_tokens():
    """契约 §1：AST 不含物理 URL token / 文件路径 / mtime / 权限。"""

    from pathlib import Path

    source = (Path(__file__).resolve().parents[1] / "src" / "arca_wiki" / "core" / "content" / "ast.py").read_text(
        encoding="utf-8"
    )
    for forbidden in ("mtime", "os.path", "pathlib"):
        assert forbidden not in source, forbidden
