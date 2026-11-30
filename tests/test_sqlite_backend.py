"""SQLite 后端（P1.9）：DDL / load-save / 事务边界 / 外键 / 父先序 / 诚实声明。

判据来源：`物理映射-数据库.md` §1 表 + `契约-Adapter.md` §1 能力声明。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
from dataclasses import replace

import pytest

from arca_wiki import sqlite_schema
from arca_wiki.adapters.filesystem.errors import AdapterRejected
from arca_wiki.adapters.sqlite import backend as SB
from arca_wiki.adapters.sqlite import schema as SS
from arca_wiki.core.content import ast
from arca_wiki.core.content.file import FileRecord
from arca_wiki.core.content.page import PROFILE_PLAIN, PROFILE_RICH, PageRecord
from arca_wiki.core.content.relation import NAVIGATION_ENTRY, RelationRecord
from arca_wiki.core.space.model import build_space

SPACE = "space_p19"
ROOT = "page_root"
A = "page_a"
B = "page_b"
C = "page_c"
F = "file_f"
G = "file_g"
REL = "rel_entry"

F_BYTES = b"abc"
F_SHA = hashlib.sha256(F_BYTES).hexdigest()
LITERAL = "<model>.tsv"


def _b_document() -> ast.Document:
    return ast.Document(
        (
            ast.Paragraph((ast.Text(text="结论：支持"),), block_id="b_b1"),
            ast.Image(file_id=F, alt="输入", block_id="b_img1"),
            ast.Image(file_id=F, alt="对照", block_id="b_img2"),
            ast.Paragraph((ast.Text(text=LITERAL),), block_id="b_lit"),
        )
    )


def make_model(*, c_order="000010", b_body=None) -> object:
    root = PageRecord(ROOT, None, "000000", "根", PROFILE_PLAIN, "根页正文", revision="rev-1")
    a = PageRecord(
        A, ROOT, "000000", "同名页", PROFILE_PLAIN, "A 的正文", file_ids=(F, G), revision="rev-1"
    )
    c = PageRecord(
        C,
        ROOT,
        c_order,
        "同名页",
        PROFILE_RICH,
        ast.Document(
            (
                ast.Paragraph(
                    (
                        ast.Text(text="见 "),
                        ast.Link(target=f"page:{B}", children=(ast.Text(text="B"),)),
                        ast.Text(text=" 的结论。"),
                    ),
                    block_id="b_c1",
                ),
            )
        ),
        revision="rev-1",
    )
    b = PageRecord(
        B,
        A,
        "000000",
        "B",
        PROFILE_RICH,
        b_body if b_body is not None else _b_document(),
        aliases=("old-b",),
        revision="rev-1",
    )
    files = (
        FileRecord(
            F,
            A,
            "f.txt",
            "text/plain",
            len(F_BYTES),
            F_SHA,
            locations_note="需按 sha256 从库内物化",
            revision="rev-1",
            source_page_id=A,
            source_revision="rev-1",
        ),
        FileRecord(
            G,
            A,
            "g.txt",
            "text/plain",
            len(F_BYTES),
            F_SHA,
            locations_note="需按 sha256 从库内物化",
            revision="rev-1",
        ),
    )
    relations = (RelationRecord(REL, f"page:{A}", f"page:{B}", NAVIGATION_ENTRY, None),)
    return build_space(SPACE, ROOT, [root, a, c, b], files=files, relations=relations)


def save(db, model=None, **kwargs):
    model = make_model() if model is None else model
    kwargs.setdefault("blobs", {F: F_BYTES, G: F_BYTES})
    return SB.save_space(model, str(db), **kwargs)


#: SQLite v1 表形状（P1.10 R3 之前：`pages` 没有 `generated` 列）。
#: 手工建库用于验证「旧库读路径自动迁移」，不依赖当前 SCHEMA_VERSION。
V1_DDL: tuple[str, ...] = (
    """
    CREATE TABLE spaces (
        space_id TEXT PRIMARY KEY, root_id TEXT NOT NULL, revision TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE pages (
        space_id TEXT NOT NULL, page_id TEXT NOT NULL, parent_id TEXT,
        order_key TEXT NOT NULL, title TEXT NOT NULL, profile TEXT NOT NULL,
        body TEXT NOT NULL, revision TEXT NOT NULL,
        PRIMARY KEY (space_id, page_id),
        FOREIGN KEY (space_id, parent_id) REFERENCES pages (space_id, page_id)
    )
    """,
    """
    CREATE TABLE files (
        space_id TEXT NOT NULL, file_id TEXT NOT NULL, owner_page_id TEXT NOT NULL,
        file_order INTEGER NOT NULL, filename TEXT NOT NULL, mime TEXT NOT NULL,
        size INTEGER NOT NULL, sha256 TEXT NOT NULL, projected INTEGER NOT NULL DEFAULT 0,
        locations_note TEXT, source_page_id TEXT, source_revision TEXT, revision TEXT NOT NULL,
        PRIMARY KEY (space_id, file_id)
    )
    """,
    """
    CREATE TABLE file_blobs (
        space_id TEXT NOT NULL, file_id TEXT NOT NULL, bytes BLOB NOT NULL,
        PRIMARY KEY (space_id, file_id)
    )
    """,
    "CREATE TABLE relations (space_id TEXT, relation_id TEXT, source_kind TEXT, source_id TEXT, target_kind TEXT, target_id TEXT, type TEXT, anchor TEXT, PRIMARY KEY (space_id, relation_id))",
    "CREATE TABLE aliases (space_id TEXT, scope TEXT, alias TEXT, target_kind TEXT, target_id TEXT, PRIMARY KEY (space_id, scope, alias))",
)


def make_v1_db(db_path) -> str:
    """手工构造 `user_version=1` 的旧库（pages 无 generated；root + A 两页）。"""

    conn = sqlite_schema.connect(str(db_path))
    try:
        for statement in V1_DDL:
            conn.execute(statement)
        conn.execute("PRAGMA user_version = 1")
        conn.execute(
            "INSERT INTO spaces VALUES (?, ?, ?)", (SPACE, ROOT, "rev-v1")
        )
        conn.execute(
            "INSERT INTO pages VALUES (?, ?, NULL, '000000', '根', 'plain-markdown/v1', '根页正文', 'rev-v1')",
            (SPACE, ROOT),
        )
        conn.execute(
            "INSERT INTO pages VALUES (?, ?, ?, '000000', 'A', 'plain-markdown/v1', 'A 的正文', 'rev-v1')",
            (SPACE, A, ROOT),
        )
    finally:
        conn.close()
    return str(db_path)


def test_inspect_reports_capability_honestly(tmp_path):
    db = tmp_path / "space.db"
    before = SB.inspect(str(db))
    assert before.usable is False and before.kind == "sqlite"
    save(db)
    after = SB.inspect(str(db))
    assert after.usable is True
    assert after.space_id == SPACE
    consistency = after.to_dict()["consistency"]
    assert consistency["atomic"] is False
    assert consistency["observed"] == "conditional"
    assert after.to_dict()["conditional_write"] == "supported"
    assert after.to_dict()["byte_limits"]["blob_bytes"] == sqlite_schema.MAX_BLOB_BYTES


def test_inspect_invalid_space_id(tmp_path):
    db = tmp_path / "space.db"
    conn = sqlite_schema.connect(str(db), create=True)
    try:
        conn.execute("INSERT INTO spaces VALUES ('bad id', 'page_root', 'rev-1')")
    finally:
        conn.close()
    cap = SB.inspect(str(db))
    assert cap.usable is False
    assert cap.space_id_valid is False
    assert any("invalid_space_id" in item for item in cap.notes)


def test_save_creates_single_file_without_sidecars(tmp_path):
    db = tmp_path / "space.db"
    result = save(db)
    assert result.consistency == "transaction-atomic"
    assert result.published == SB.MODEL_TABLES
    assert sorted(os.listdir(tmp_path)) == ["space.db"]
    assert db.read_bytes()[:16] == b"SQLite format 3\x00"


def test_roundtrip_preserves_profiles_and_bodies(tmp_path):
    db = tmp_path / "space.db"
    original = make_model()
    save(db, original)
    result = SB.load_space(str(db), trusted_window=True)
    assert result.usable
    loaded = result.model
    assert {key: record.content_profile for key, record in loaded.pages.items()} == {
        ROOT: PROFILE_PLAIN,
        A: PROFILE_PLAIN,
        C: PROFILE_RICH,
        B: PROFILE_RICH,
    }
    assert loaded.pages[ROOT].content == "根页正文"
    assert loaded.pages[A].content == "A 的正文"
    assert loaded.pages[B].content == original.pages[B].content
    assert loaded.pages[C].content == original.pages[C].content


def test_roundtrip_preserves_tree_order_and_titles(tmp_path):
    db = tmp_path / "space.db"
    original = make_model()
    save(db, original)
    loaded = SB.load_space(str(db), trusted_window=True).model
    for page_id in (ROOT, A, B, C):
        assert loaded.pages[page_id].parent_id == original.pages[page_id].parent_id
        assert loaded.pages[page_id].order == original.pages[page_id].order
        assert loaded.pages[page_id].title == original.pages[page_id].title
    assert loaded.revision  # 内容派生修订非空


def test_roundtrip_preserves_file_order_and_metadata(tmp_path):
    db = tmp_path / "space.db"
    save(db)
    loaded = SB.load_space(str(db), trusted_window=True).model
    assert loaded.pages[A].file_ids == (F, G)  # file_order 由 owner 的排列派生
    assert loaded.files[F].filename == "f.txt"
    assert loaded.files[F].media_type == "text/plain"
    assert loaded.files[F].sha256 == F_SHA
    assert loaded.files[F].size == len(F_BYTES)
    assert loaded.files[F].revision == f"rev-{F_SHA[:16]}"
    assert loaded.files[F].locations_note == "需按 sha256 从库内物化"
    assert loaded.files[F].source_page_id == A


def test_roundtrip_preserves_relations_and_aliases(tmp_path):
    db = tmp_path / "space.db"
    save(db)
    loaded = SB.load_space(str(db), trusted_window=True).model
    relation = loaded.relations[0]
    assert (relation.relation_id, relation.source, relation.target) == (
        REL,
        f"page:{A}",
        f"page:{B}",
    )
    assert [(item.scope, item.alias, item.target) for item in loaded.aliases] == [
        (SPACE, "old-b", f"page:{B}")
    ]


def test_page_alias_is_normalized_to_alias_table(tmp_path):
    db = tmp_path / "space.db"
    save(db)
    loaded = SB.load_space(str(db), trusted_window=True).model
    assert loaded.pages[B].aliases == ()  # 物理住址归一：读回统一为 AliasRecord
    conn = sqlite_schema.connect(str(db))
    try:
        row = conn.execute(
            "SELECT target_kind, target_id FROM aliases WHERE scope = ? AND alias = 'old-b'",
            (SPACE,),
        ).fetchone()
    finally:
        conn.close()
    assert (row["target_kind"], row["target_id"]) == ("page", B)


def test_plain_body_stored_as_verbatim_markdown(tmp_path):
    db = tmp_path / "space.db"
    save(db)
    conn = sqlite_schema.connect(str(db))
    try:
        body = conn.execute("SELECT body FROM pages WHERE page_id = ?", (A,)).fetchone()["body"]
    finally:
        conn.close()
    assert body == "A 的正文"  # 不是 JSON、不是派生 AST


def test_rich_body_stored_as_canonical_ast_json(tmp_path):
    db = tmp_path / "space.db"
    save(db)
    conn = sqlite_schema.connect(str(db))
    try:
        body = conn.execute("SELECT body FROM pages WHERE page_id = ?", (B,)).fetchone()["body"]
    finally:
        conn.close()
    payload = json.loads(body)
    assert payload["schema"] == ast.CONTENT_SCHEMA
    assert ast.document_from_dict(payload) == _b_document()
    assert body == json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def test_file_bytes_live_inside_db(tmp_path):
    db = tmp_path / "space.db"
    save(db)
    map_ = SB.read_blob_map(str(db))
    assert map_ == {F: F_BYTES, G: F_BYTES}
    assert SB.read_blob(str(db), F) == F_BYTES
    assert sorted(os.listdir(tmp_path)) == ["space.db"]  # 没有旁挂字节文件


def test_load_consistency_is_observed_only_with_trusted_window(tmp_path):
    db = tmp_path / "space.db"
    save(db)
    mixed = SB.load_space(str(db))
    assert mixed.consistency == "mixed"
    assert "未声明" in mixed.consistency_reason
    observed = SB.load_space(str(db), trusted_window=True)
    assert observed.consistency == "observed"
    assert "data_version" in observed.consistency_reason


def test_load_missing_db_is_violation_and_does_not_create(tmp_path):
    db = tmp_path / "absent.db"
    result = SB.load_space(str(db))
    assert result.model is None
    assert [item.code for item in result.violations] == ["sqlite_missing"]
    assert not db.exists()


def test_load_non_sqlite_file_reports_schema_missing(tmp_path):
    db = tmp_path / "junk.db"
    db.write_bytes(b"not a sqlite database at all")
    result = SB.load_space(str(db))
    assert result.model is None
    assert [item.code for item in result.violations] in (
        ["sqlite_schema_missing"],
        ["sqlite_unreadable"],
    )


# ---------------------------------------------------------------------------
# P1.10 终修 · P2-1：旧 v1 库读路径（自动迁移 / 映射错误）
# ---------------------------------------------------------------------------


def test_v1_database_load_auto_migrates_and_preserves_data(tmp_path):
    db = make_v1_db(tmp_path / "v1.db")
    conn = sqlite_schema.connect(db)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
        assert "generated" not in {row[1] for row in conn.execute("PRAGMA table_info(pages)")}
    finally:
        conn.close()

    result = SB.load_space(db, trusted_window=True)
    assert result.usable is True
    assert set(result.model.pages) == {ROOT, A}
    assert result.model.pages[ROOT].content == "根页正文"
    assert all(record.generated is False for record in result.model.pages.values())

    conn = sqlite_schema.connect(db)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == sqlite_schema.SCHEMA_VERSION
        assert "generated" in {row[1] for row in conn.execute("PRAGMA table_info(pages)")}
    finally:
        conn.close()


def test_v1_subtree_load_auto_migrates_and_generated_false(tmp_path):
    db = make_v1_db(tmp_path / "v1.db")
    model = SB.load_subtree_model(db, ROOT)
    assert set(model.pages) == {ROOT, A}
    assert model.pages[ROOT].generated is False
    assert model.pages[A].generated is False

    conn = sqlite_schema.connect(db)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == sqlite_schema.SCHEMA_VERSION
    finally:
        conn.close()


def test_subtree_operational_error_is_mapped_to_rejection(tmp_path, monkeypatch):
    """迁移被绕过时，裸 `OperationalError: no such column: generated` 不得漏出。"""

    db = make_v1_db(tmp_path / "v1.db")
    monkeypatch.setattr(SB, "_migrate_for_read", lambda conn, ref: None)
    with pytest.raises(AdapterRejected) as info:
        SB.load_subtree_model(db, ROOT)
    assert info.value.code == "invalid_tree"
    assert "子树读取失败" in info.value.message
    assert isinstance(info.value.__cause__, sqlite3.Error)


def test_v1_migration_failure_reports_schema_outdated(tmp_path, monkeypatch):
    db = make_v1_db(tmp_path / "v1.db")

    def boom(conn):
        raise sqlite3.OperationalError("attempt to write a readonly database")

    monkeypatch.setattr(SB.schema, "migrate", boom)
    result = SB.load_space(db)
    assert result.model is None
    assert [item.code for item in result.violations] == ["schema_outdated"]
    assert "自动迁移失败" in result.violations[0].message

    conn = sqlite_schema.connect(db)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1  # 迁移事务整体回滚
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# P1.10 终修 · P3-3：generated_pages notice（与目录后端对称）
# ---------------------------------------------------------------------------


def test_load_reports_generated_pages_notice(tmp_path):
    db = tmp_path / "space.db"
    model = make_model()
    pages = [
        replace(record, generated=(record.page_id == C))
        for record in model.pages.values()
    ]
    model = build_space(
        SPACE, ROOT, pages, files=model.files.values(), relations=model.relations
    )
    save(db, model)
    result = SB.load_space(str(db))
    notices = [item for item in result.notices if item.code == "generated_pages"]
    assert len(notices) == 1
    assert C in notices[0].message
    assert result.model.pages[C].generated is True


def test_save_rejects_structural_errors(tmp_path):
    db = tmp_path / "space.db"
    broken = make_model(c_order="000000")  # 与 A 同级 order 冲突
    with pytest.raises(AdapterRejected) as info:
        save(db, broken)
    assert info.value.code == "invalid_tree"
    assert not db.exists()  # 结构错误在开库之前拒绝


def test_save_rejects_missing_blob(tmp_path):
    db = tmp_path / "space.db"
    with pytest.raises(AdapterRejected) as info:
        SB.save_space(make_model(), str(db), blobs={F: F_BYTES})
    assert info.value.code == "invalid_tree"
    assert "G" in info.value.message or G in info.value.message
    assert not db.exists()


def test_save_rejects_sha_mismatch(tmp_path):
    db = tmp_path / "space.db"
    with pytest.raises(AdapterRejected) as info:
        SB.save_space(make_model(), str(db), blobs={F: b"wrong", G: F_BYTES})
    assert info.value.code == "invalid_tree"
    assert not db.exists()


def test_save_rejects_oversize_blob(tmp_path):
    db = tmp_path / "space.db"
    with pytest.raises(AdapterRejected) as info:
        save(db, max_blob_bytes=2)
    assert info.value.code == "object_write_failed"
    assert not db.exists()


def test_save_rejects_multiple_spaces_and_preserves_rows(tmp_path):
    db = tmp_path / "space.db"
    conn = sqlite_schema.connect(str(db), create=True)
    try:
        conn.execute("INSERT INTO spaces VALUES (?, 'page_root', 'rev-old')", (SPACE,))
        conn.execute("INSERT INTO spaces VALUES ('space_other', 'page_root', 'rev-1')")
    finally:
        conn.close()
    with pytest.raises(AdapterRejected) as info:
        save(db)
    assert info.value.code == "invalid_tree"
    assert "只承载一个 Space" in info.value.message
    conn = sqlite_schema.connect(str(db))
    try:
        rows = conn.execute("SELECT space_id FROM spaces ORDER BY space_id").fetchall()
    finally:
        conn.close()
    assert [row["space_id"] for row in rows] == ["space_other", SPACE]  # 两行原样保留


def test_save_rejects_foreign_space(tmp_path):
    db = tmp_path / "space.db"
    save(db)
    other = build_space(
        "space_other",
        ROOT,
        [PageRecord(ROOT, None, "000000", "根", PROFILE_PLAIN, "别的", revision="rev-1")],
    )
    with pytest.raises(AdapterRejected) as info:
        SB.save_space(other, str(db), blobs={})
    assert info.value.code == "invalid_tree"
    assert "另一个 Space" in info.value.message


def test_expected_revision_matches_and_conflicts(tmp_path):
    db = tmp_path / "space.db"
    save(db)
    first = SB.load_space(str(db), trusted_window=True).model
    assert first.revision
    save(db, expected_revision=first.revision)  # 同修订可重放（幂等）
    with pytest.raises(AdapterRejected) as info:
        save(db, expected_revision="rev-deadbeefdeadbeef")
    assert info.value.code == "revision_conflict"
    # 冲突时一字节不改
    assert SB.load_space(str(db), trusted_window=True).model.revision == first.revision


def test_expected_revision_stable_with_multiple_relations(tmp_path):
    db = tmp_path / "space.db"
    model = make_model()
    relations = model.relations + (
        RelationRecord("rel_z", f"page:{A}", f"page:{C}", "cites", None),
    )
    model = build_space(
        SPACE, ROOT, model.pages.values(), files=model.files.values(), relations=relations
    )
    save(db, model)
    loaded = SB.load_space(str(db), trusted_window=True).model
    save(db, loaded, expected_revision=loaded.revision)  # 读写两侧的空间修订口径必须一致
    assert SB.load_space(str(db), trusted_window=True).model.revision == loaded.revision


def test_expected_revision_requires_existing_row(tmp_path):
    db = tmp_path / "space.db"
    with pytest.raises(AdapterRejected) as info:
        save(db, expected_revision="rev-1234567890abcdef")
    assert info.value.code == "revision_conflict"
    assert not db.exists()


def test_transaction_rolls_back_on_mid_write_failure(tmp_path, monkeypatch):
    db = tmp_path / "space.db"
    save(db)
    before = SB.load_space(str(db), trusted_window=True).model

    def boom(record):  # 在事务内、spaces 已删之后失败
        raise RuntimeError("injected mid-write failure")

    monkeypatch.setattr(SB, "_body_text", boom)
    changed = make_model(b_body=ast.Document((ast.Paragraph((ast.Text(text="改了"),), block_id="b_x"),)))
    with pytest.raises(RuntimeError):
        save(db, changed)
    monkeypatch.undo()

    after = SB.load_space(str(db), trusted_window=True).model
    assert after.revision == before.revision
    assert after.pages[B].content == before.pages[B].content


def test_foreign_keys_enforced_on_each_connection(tmp_path):
    db = tmp_path / "fk.db"
    conn = sqlite_schema.connect(str(db), create=True)
    try:
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO pages (space_id, page_id, parent_id, order_key, title, profile, body, revision) "
                "VALUES ('space_x', 'page_child', 'page_missing', '000000', 't', 'plain-markdown/v1', 'b', 'r')"
            )
        conn.execute("INSERT INTO spaces VALUES ('space_x', 'page_root', 'rev-1')")
        conn.execute(
            "INSERT INTO pages (space_id, page_id, parent_id, order_key, title, profile, body, revision) "
            "VALUES ('space_x', 'page_root', NULL, '000000', 'r', 'plain-markdown/v1', 'b', 'r')"
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO files (space_id, file_id, owner_page_id, file_order, filename, mime, size, sha256, revision) "
                "VALUES ('space_x', 'file_x', 'page_missing', 0, 'f', 'text/plain', 0, ?, 'r')",
                ("a" * 64,),
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO pages (space_id, page_id, parent_id, order_key, title, profile, body, revision) "
                "VALUES ('space_other', 'page_z', 'page_root', '000000', 'z', 'plain-markdown/v1', 'b', 'r')"
            )
    finally:
        conn.close()


def test_parent_first_order_puts_parents_before_children(tmp_path):
    model = make_model()
    disordered = dict(reversed(list(model.pages.items())))
    assert list(disordered) == [B, C, A, ROOT]  # 反序输入：子先父后
    ordered = SB._parent_first(disordered)
    placed: set[str] = set()
    for record in ordered:
        if record.parent_id is not None:
            assert record.parent_id in placed
        placed.add(record.page_id)


def test_save_deep_tree_roundtrips(tmp_path):
    db = tmp_path / "space.db"
    deep = PageRecord("page_deep", B, "000000", "深", PROFILE_PLAIN, "深正文", revision="rev-1")
    model = make_model()
    # 直接重建（build_space 不校验拓扑顺序，父先序由后端负责）
    pages = list(model.pages.values()) + [deep]
    model = build_space(SPACE, ROOT, pages, files=model.files.values(), relations=model.relations)
    save(db, model)
    loaded = SB.load_space(str(db), trusted_window=True).model
    assert loaded.pages["page_deep"].parent_id == B


def test_load_flags_revision_tampering(tmp_path):
    db = tmp_path / "space.db"
    save(db)
    conn = sqlite_schema.connect(str(db))
    try:
        conn.execute("UPDATE pages SET revision = 'rev-forged' WHERE page_id = ?", (A,))
        conn.execute("UPDATE spaces SET revision = 'rev-forged'")
    finally:
        conn.close()
    result = SB.load_space(str(db), trusted_window=True)
    codes = {item.code for item in result.notices}
    assert "page_revision_mismatch" in codes
    assert "space_revision_mismatch" in codes
    assert result.model.revision != "rev-forged"


def test_load_flags_missing_blob(tmp_path):
    db = tmp_path / "space.db"
    save(db)
    conn = sqlite_schema.connect(str(db))
    try:
        conn.execute("DELETE FROM file_blobs WHERE file_id = ?", (F,))
    finally:
        conn.close()
    result = SB.load_space(str(db), trusted_window=True)
    assert "file_missing" in {item.code for item in result.errors}
    assert result.usable is False
    with pytest.raises(AdapterRejected):
        SB.load_space_model(str(db))


def test_load_flags_unregistered_blob(tmp_path):
    db = tmp_path / "space.db"
    save(db)
    conn = sqlite_schema.connect(str(db))
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute(
            "INSERT INTO file_blobs (space_id, file_id, bytes) VALUES (?, 'file_ghost', ?)",
            (SPACE, b"ghost"),
        )
    finally:
        conn.close()
    result = SB.load_space(str(db), trusted_window=True)
    assert "unregistered_blob" in {item.code for item in result.notices}


def test_load_multiple_spaces_reports(tmp_path):
    db = tmp_path / "space.db"
    save(db)
    conn = sqlite_schema.connect(str(db))
    try:
        conn.execute("INSERT INTO spaces VALUES ('space_second', 'page_root', 'rev-1')")
    finally:
        conn.close()
    result = SB.load_space(str(db))
    assert result.model is None
    assert "multiple_spaces_in_file" in {item.code for item in result.violations}


def test_read_blob_map_missing_db_raises(tmp_path):
    with pytest.raises(AdapterRejected):
        SB.read_blob_map(str(tmp_path / "absent.db"))


def test_copy_db_file_equals_whole_space(tmp_path):
    db = tmp_path / "space.db"
    save(db)
    copy = tmp_path / "copied.db"
    shutil.copy2(db, copy)
    original = SB.load_space(str(db), trusted_window=True).model
    copied = SB.load_space(str(copy), trusted_window=True).model
    assert copied.revision == original.revision
    assert {key: record.content for key, record in copied.pages.items()} == {
        key: record.content for key, record in original.pages.items()
    }
    assert SB.read_blob_map(str(copy)) == SB.read_blob_map(str(db))


def test_save_updates_space_revision_when_content_changes(tmp_path):
    db = tmp_path / "space.db"
    save(db)
    first = SB.load_space(str(db), trusted_window=True).model.revision
    save(db, make_model(b_body=ast.Document((ast.Paragraph((ast.Text(text="新结论"),), block_id="b_b1"),))))
    second = SB.load_space(str(db), trusted_window=True).model.revision
    assert second != first


def test_relation_external_and_block_endpoints_roundtrip(tmp_path):
    db = tmp_path / "space.db"
    model = make_model()
    relations = model.relations + (
        RelationRecord("rel_web", f"page:{A}", "https://example.com/x", "cites", None),
        RelationRecord("rel_block", f"page:{A}", f"block:{B}:b_b1", "anchors", "b_b1"),
    )
    model = build_space(
        SPACE, ROOT, model.pages.values(), files=model.files.values(), relations=relations
    )
    save(db, model)
    loaded = SB.load_space(str(db), trusted_window=True).model
    by_id = {record.relation_id: record for record in loaded.relations}
    assert by_id["rel_web"].target == "https://example.com/x"
    assert by_id["rel_block"].target == f"block:{B}:b_b1"


def test_schema_module_exposes_same_ddl():
    assert SS.MAX_BLOB_BYTES == sqlite_schema.MAX_BLOB_BYTES
    assert "CREATE TABLE IF NOT EXISTS pages" in "\n".join(SS.DDL)
    assert any("CREATE TABLE IF NOT EXISTS snapshots" in statement for statement in SS.DDL)
    assert any("CREATE TABLE IF NOT EXISTS pins" in statement for statement in SS.DDL)


def test_snapshot_ledger_table_is_append_only(tmp_path):
    from arca_wiki import store as S

    db = str(tmp_path / "space.db")
    save(db)
    ledger = S.SqliteLedger(db)
    ledger.append_snapshot(
        snap_id="s1",
        label="l",
        trigger="manual",
        semantic_hash="a" * 64,
        recovery_payload=S.RecoveryPayload("b" * 64, ()),
    )
    conn = sqlite_schema.connect(db)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO snapshots (seq, kind, created_at, line_bytes) VALUES (1, 'pin', 'x', ?)", (b"x",))
    finally:
        conn.close()
