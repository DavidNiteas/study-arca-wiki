"""manifest v2（`storage` / `ref`）+ `save_space` 双写（version-chain M1-A）。

三块：

1. **v1 字节不动**：文本-only 条目序列化时不写 `storage`/`ref`，schema 仍是 `wiki-files/v1`。
2. **v1/v2 都能读**：v1 条目按 `text` 解读；v2 条目按声明读；非法形状 fail-closed。
3. **双写**：`storage=objects` 的 File 先落 `<page>/__files__/objects/ab/cd/<sha256>`，
   再物化 `<page>/__files__/<path>` 并写 v2 manifest；对象与物化视图字节同 sha，重复 save 幂等。
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import replace

import pytest

import fsfix
from arca_wiki.adapters.filesystem import backend as B
from arca_wiki.adapters.filesystem import layout as L
from arca_wiki.adapters.filesystem import objects as O
from arca_wiki.adapters.filesystem.errors import AdapterRejected, StructureError
from arca_wiki.core.content.file import STORAGE_OBJECTS, STORAGE_TEXT
from arca_wiki.core.space import commands as cmds
from arca_wiki.core.space import model as sm

PAYLOAD = b"attachment bytes\n"
PAYLOAD_SHA = hashlib.sha256(PAYLOAD).hexdigest()


def _text_space(tmp_path):
    """标准树（alpha/__files__/report.md 是 text 域）。"""

    return fsfix.make_space(tmp_path)


def _structure_code(callable_) -> str:
    with pytest.raises(StructureError) as excinfo:
        callable_()
    return excinfo.value.detail_code


def _objects_model(tmp_path):
    """标准树 + 把 alpha 的 report 改成 storage=objects（字节与声明保持一致）。

    M2 起 objects 条目不再有物化副本；这里把夹具里的 `__files__/report.md` 删掉，
    模拟「只有对象区权威字节」的真实状态。
    """

    root = _text_space(tmp_path)
    loaded = B.load_space(str(root))
    record = loaded.model.files[fsfix.FILE_ID]
    patched = replace(record, storage=STORAGE_OBJECTS)
    files = dict(loaded.model.files)
    files[fsfix.FILE_ID] = patched
    model = sm.replace_space(loaded.model, files=files)
    os.unlink(root / "alpha" / "__files__" / "report.md")
    return root, loaded.page_paths, model


def _manifest(root, page_rel="alpha") -> dict:
    return fsfix.read_json(root, f"{page_rel}/__files__/manifest.json") if page_rel else fsfix.read_json(
        root, "__files__/manifest.json"
    )


# ---------------------------------------------------------------------------
# 条目序列化：文本-only 绝不新增键
# ---------------------------------------------------------------------------


def test_text_entry_serialises_exactly_as_v1():
    entry = L.ManifestEntry(
        file_id="file_1", path="a.md", media_type="text/markdown", sha256="0" * 64, size=3
    )
    assert entry.storage == STORAGE_TEXT
    assert entry.ref is None
    assert entry.to_dict() == {
        "file_id": "file_1",
        "path": "a.md",
        "media_type": "text/markdown",
        "sha256": "0" * 64,
        "size": 3,
    }


def test_objects_entry_serialises_storage_and_ref():
    ref = {"project": "up/proj", "page": "page_a", "sha256": "a" * 64, "commit": "c0ffee"}
    entry = L.ManifestEntry(
        file_id="file_1",
        path="a.md",
        media_type="text/markdown",
        sha256="0" * 64,
        size=3,
        storage=STORAGE_OBJECTS,
        ref=ref,
    )
    data = entry.to_dict()
    assert data["storage"] == "objects"
    assert data["ref"] == ref
    assert entry.uses_objects is True


# ---------------------------------------------------------------------------
# 读取兼容
# ---------------------------------------------------------------------------


def test_read_v1_manifest_defaults_to_text(tmp_path):
    root = _text_space(tmp_path)
    entries, notices = L.read_manifest(str(root), "alpha")
    assert notices == ()
    assert entries[0].storage == STORAGE_TEXT
    assert entries[0].ref is None


def test_read_v2_manifest_reads_storage_and_ref(tmp_path):
    root = _text_space(tmp_path)
    ref = {"project": "up/proj", "page": "page_a", "sha256": "a" * 64, "commit": "c0ffee"}
    entry = {
        "file_id": fsfix.FILE_ID,
        "path": "report.md",
        "media_type": "text/markdown",
        "sha256": fsfix.REPORT_SHA,
        "size": len(fsfix.REPORT_BYTES),
        "storage": "objects",
        "ref": ref,
    }
    fsfix.write_json(root, "alpha/__files__/manifest.json", fsfix.manifest([entry], schema=L.FILES_SCHEMA_V2))
    entries, _ = L.read_manifest(str(root), "alpha")
    assert entries[0].storage == STORAGE_OBJECTS
    assert entries[0].ref == ref
    assert entries[0].uses_objects is True


def test_read_manifest_unknown_storage_rejected(tmp_path):
    root = _text_space(tmp_path)
    entry = {
        "file_id": "f",
        "path": "a.md",
        "sha256": fsfix.REPORT_SHA,
        "size": 1,
        "storage": "cloud",
    }
    fsfix.write_json(root, "alpha/__files__/manifest.json", fsfix.manifest([entry]))
    assert _structure_code(lambda: L.read_manifest(str(root), "alpha")) == "invalid_files_manifest"


@pytest.mark.parametrize(
    "bad_ref",
    [
        "not-a-mapping",
        {"project": "p", "page": "q", "sha256": "s"},  # 缺 commit
        {  # 多了契约外键
            "project": "p",
            "page": "q",
            "sha256": "s",
            "commit": "c",
            "extra": "x",
        },
        {  # 值不是字符串
            "project": "p",
            "page": "q",
            "sha256": "s",
            "commit": 7,
        },
    ],
)
def test_read_manifest_bad_ref_rejected(tmp_path, bad_ref):
    root = _text_space(tmp_path)
    entry = {
        "file_id": "f",
        "path": "a.md",
        "sha256": fsfix.REPORT_SHA,
        "size": 1,
        "storage": "objects",
        "ref": bad_ref,
    }
    fsfix.write_json(root, "alpha/__files__/manifest.json", fsfix.manifest([entry], schema=L.FILES_SCHEMA_V2))
    assert _structure_code(lambda: L.read_manifest(str(root), "alpha")) == "invalid_files_manifest"


# ---------------------------------------------------------------------------
# P3-5：v1 清单不得夹带 v2 字段（fail-closed）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "v2_fields",
    [
        {"storage": "objects"},
        {"ref": {"project": "p", "page": "q", "sha256": "s", "commit": "c"}},
        {"storage": "objects", "ref": None},
    ],
)
def test_v1_manifest_with_v2_fields_rejected(tmp_path, v2_fields):
    root = _text_space(tmp_path)
    entry = {
        "file_id": "f",
        "path": "a.md",
        "sha256": fsfix.REPORT_SHA,
        "size": 1,
        **v2_fields,
    }
    fsfix.write_json(root, "alpha/__files__/manifest.json", fsfix.manifest([entry], schema=L.FILES_SCHEMA_V1))
    assert _structure_code(lambda: L.read_manifest(str(root), "alpha")) == "invalid_files_manifest"


def test_v1_manifest_with_explicit_text_storage_is_tolerated(tmp_path):
    """v1 里显式写 `storage: "text"` / `ref: null` 不改变语义，按兼容读取放行。"""

    root = _text_space(tmp_path)
    entry = {
        "file_id": fsfix.FILE_ID,
        "path": "report.md",
        "media_type": "text/markdown",
        "sha256": fsfix.REPORT_SHA,
        "size": len(fsfix.REPORT_BYTES),
        "storage": "text",
        "ref": None,
    }
    fsfix.write_json(root, "alpha/__files__/manifest.json", fsfix.manifest([entry], schema=L.FILES_SCHEMA_V1))
    entries, _ = L.read_manifest(str(root), "alpha")
    assert entries[0].storage == STORAGE_TEXT
    assert entries[0].ref is None


# ---------------------------------------------------------------------------
# 渲染：schema 选择
# ---------------------------------------------------------------------------


def _render(model):
    outputs, _ = L.render_space(model)
    return outputs


def test_render_keeps_v1_for_text_only_page(tmp_path):
    root = _text_space(tmp_path)
    loaded = B.load_space(str(root))
    outputs = _render(loaded.model)
    manifest = json.loads(outputs["alpha/__files__/manifest.json"].decode("utf-8"))
    assert manifest["schema"] == L.FILES_SCHEMA_V1
    assert "storage" not in manifest["files"][0]
    assert "ref" not in manifest["files"][0]


def test_render_emits_v2_for_objects_page(tmp_path):
    _root, _paths, model = _objects_model(tmp_path)
    outputs = _render(model)
    manifest = json.loads(outputs["alpha/__files__/manifest.json"].decode("utf-8"))
    assert manifest["schema"] == L.FILES_SCHEMA_V2
    assert manifest["files"][0]["storage"] == "objects"


# ---------------------------------------------------------------------------
# save 双写
# ---------------------------------------------------------------------------


def test_save_writes_objects_only_without_materialised_copy(tmp_path):
    root, page_paths, model = _objects_model(tmp_path)
    save = B.save_space(model, str(root), page_paths=page_paths, blobs={fsfix.FILE_ID: fsfix.REPORT_BYTES})

    object_path = root / O.object_rel("alpha", fsfix.REPORT_SHA).replace("/", os.sep)
    materialised = root / "alpha" / "__files__" / "report.md"
    assert object_path.is_file()
    assert not materialised.exists(), "M2：objects 条目不再写 __files__/<path> 物化副本"
    assert object_path.read_bytes() == fsfix.REPORT_BYTES
    assert hashlib.sha256(object_path.read_bytes()).hexdigest() == fsfix.REPORT_SHA
    assert len(O.inventory(str(root), "alpha")) == 1

    manifest = _manifest(root)
    assert manifest["schema"] == L.FILES_SCHEMA_V2
    assert manifest["files"][0]["storage"] == "objects"
    assert save.file_verify["objects"] == {"files": 1, "written": 1, "present": 0}


def test_save_second_time_is_idempotent_for_objects(tmp_path):
    root, page_paths, model = _objects_model(tmp_path)
    B.save_space(model, str(root), page_paths=page_paths, blobs={fsfix.FILE_ID: fsfix.REPORT_BYTES})
    again = B.save_space(model, str(root), page_paths=page_paths, blobs={fsfix.FILE_ID: fsfix.REPORT_BYTES})
    assert again.file_verify["objects"] == {"files": 1, "written": 0, "present": 1}
    # 幂等没有改写对象：只剩一份字节，且仍通过内容寻址校验
    listed = O.inventory(str(root), "alpha")
    assert len(listed) == 1
    assert O.verify(str(root), "alpha", fsfix.REPORT_SHA).ok is True
    assert not (root / "alpha" / "__files__" / "report.md").exists()


# ---------------------------------------------------------------------------
# P2-1：写路径语义的「在位」判定与自愈
# ---------------------------------------------------------------------------


def _object_path(root):
    return root / O.object_rel("alpha", fsfix.REPORT_SHA).replace("/", os.sep)


def _pointer_bytes():
    return (
        b"version https://git-lfs.github.com/spec/v1\n"
        b"oid sha256:" + fsfix.REPORT_SHA.encode("ascii") + b"\n"
        b"size " + str(len(fsfix.REPORT_BYTES)).encode("ascii") + b"\n"
    )


def test_save_pointer_without_bytes_fails_closed_with_lfs_pull_hint(tmp_path):
    """对象是未拉取的 LFS 指针且调用方没给字节 → 拒绝，并提示 git lfs pull。"""

    root, page_paths, model = _objects_model(tmp_path)
    B.save_space(model, str(root), page_paths=page_paths, blobs={fsfix.FILE_ID: fsfix.REPORT_BYTES})
    loaded = B.load_space(str(root))
    _object_path(root).write_bytes(_pointer_bytes())

    with pytest.raises(AdapterRejected) as excinfo:
        B.save_space(loaded.model, str(root), page_paths=loaded.page_paths, blobs={})
    assert excinfo.value.code == "invalid_tree"
    assert any("git lfs pull" in hint for hint in excinfo.value.hints)
    # fail-closed：指针没被当成对象字节吞掉，工作树仍是原指针
    assert _object_path(root).read_bytes() == _pointer_bytes()


def test_save_with_bytes_heals_pointer_object(tmp_path):
    """本次 save 带真实字节 → 覆盖未拉取的指针（lfs-swap 工作树应持真实字节）。"""

    root, page_paths, model = _objects_model(tmp_path)
    B.save_space(model, str(root), page_paths=page_paths, blobs={fsfix.FILE_ID: fsfix.REPORT_BYTES})
    loaded = B.load_space(str(root))
    _object_path(root).write_bytes(_pointer_bytes())

    save = B.save_space(
        loaded.model,
        str(root),
        page_paths=loaded.page_paths,
        blobs={fsfix.FILE_ID: fsfix.REPORT_BYTES},
    )

    assert _object_path(root).read_bytes() == fsfix.REPORT_BYTES
    assert O.verify(str(root), "alpha", fsfix.REPORT_SHA).ok is True
    assert save.file_verify["objects"]["written"] == 1


def test_save_rejects_hardlinked_object(tmp_path):
    """对象被外部做成硬链接（nlink=2）→ save 必须报错，不得静默算作 present。"""

    root, page_paths, model = _objects_model(tmp_path)
    B.save_space(model, str(root), page_paths=page_paths, blobs={fsfix.FILE_ID: fsfix.REPORT_BYTES})
    target = _object_path(root)
    victim = tmp_path / "victim.bin"
    victim.write_bytes(b"elsewhere")
    target.unlink()
    os.link(victim, target)

    with pytest.raises(AdapterRejected) as excinfo:
        B.save_space(model, str(root), page_paths=page_paths, blobs={fsfix.FILE_ID: fsfix.REPORT_BYTES})
    assert excinfo.value.code == "invalid_tree"
    assert "E_HARDLINK_TARGET" in str(excinfo.value)
    # 没有把硬链接当「已就位」吞掉；也没有写任何物化副本
    assert target.read_bytes() == b"elsewhere"
    assert not (root / "alpha" / "__files__" / "report.md").exists()


def test_save_heals_tampered_object(tmp_path):
    """对象在位但字节被篡改 → save 用本次字节重写（自愈），verify 恢复 ok。"""

    root, page_paths, model = _objects_model(tmp_path)
    B.save_space(model, str(root), page_paths=page_paths, blobs={fsfix.FILE_ID: fsfix.REPORT_BYTES})
    target = _object_path(root)
    target.write_bytes(b"TAMPERED")
    assert O.verify(str(root), "alpha", fsfix.REPORT_SHA).reason == "sha_mismatch"

    # 物化副本已不存在；自愈的字节来源是本次 save 的 blobs
    healed = B.save_space(
        model, str(root), page_paths=page_paths, blobs={fsfix.FILE_ID: fsfix.REPORT_BYTES}
    )
    assert healed.file_verify["objects"] == {"files": 1, "written": 1, "present": 0}
    assert target.read_bytes() == fsfix.REPORT_BYTES
    assert O.verify(str(root), "alpha", fsfix.REPORT_SHA).ok is True
    assert not (root / "alpha" / "__files__" / "report.md").exists()


def test_save_rejects_object_path_occupied_by_directory(tmp_path):
    """末段是目录 → 不得当 present（fail-closed 报 invalid_tree）。"""

    root, page_paths, model = _objects_model(tmp_path)
    B.save_space(model, str(root), page_paths=page_paths, blobs={fsfix.FILE_ID: fsfix.REPORT_BYTES})
    target = _object_path(root)
    target.unlink()
    target.mkdir()

    with pytest.raises(AdapterRejected) as excinfo:
        B.save_space(model, str(root), page_paths=page_paths, blobs={fsfix.FILE_ID: fsfix.REPORT_BYTES})
    assert excinfo.value.code == "invalid_tree"
    assert "E_PATH_INVALID" in str(excinfo.value)
    assert target.is_dir()  # 没有被当成文件回读/覆盖


def test_save_heals_missing_object_from_supplied_bytes(tmp_path):
    """对象丢了且没有物化副本 → 本次 save 的 blobs 就是字节来源，应自愈。"""

    root, page_paths, model = _objects_model(tmp_path)
    B.save_space(model, str(root), page_paths=page_paths, blobs={fsfix.FILE_ID: fsfix.REPORT_BYTES})
    object_path = root / O.object_rel("alpha", fsfix.REPORT_SHA).replace("/", os.sep)
    object_path.unlink()
    assert not (root / "alpha" / "__files__" / "report.md").exists()

    healed = B.save_space(
        model, str(root), page_paths=page_paths, blobs={fsfix.FILE_ID: fsfix.REPORT_BYTES}
    )
    assert healed.file_verify["objects"] == {"files": 1, "written": 1, "present": 0}
    assert object_path.read_bytes() == fsfix.REPORT_BYTES
    assert not (root / "alpha" / "__files__" / "report.md").exists()


def test_load_objects_locations_and_file_paths_point_to_object(tmp_path):
    root, page_paths, model = _objects_model(tmp_path)
    B.save_space(model, str(root), page_paths=page_paths, blobs={fsfix.FILE_ID: fsfix.REPORT_BYTES})

    reloaded = B.load_space(str(root))
    record = reloaded.model.files[fsfix.FILE_ID]
    object_rel = O.object_rel("alpha", fsfix.REPORT_SHA)
    assert record.locations == ({"kind": "objects", "path": object_rel},)
    assert record.path == "report.md"
    assert reloaded.file_paths[fsfix.FILE_ID] == object_rel


def test_load_save_round_trip_preserves_objects_storage(tmp_path):
    root, page_paths, model = _objects_model(tmp_path)
    B.save_space(model, str(root), page_paths=page_paths, blobs={fsfix.FILE_ID: fsfix.REPORT_BYTES})
    assert not (root / "alpha" / "__files__" / "report.md").exists()

    reloaded = B.load_space(str(root))
    assert reloaded.usable
    assert reloaded.model.files[fsfix.FILE_ID].storage == STORAGE_OBJECTS
    assert reloaded.model.files[fsfix.FILE_ID].path == "report.md"

    B.save_space(reloaded.model, str(root), page_paths=reloaded.page_paths)
    assert _manifest(root)["schema"] == L.FILES_SCHEMA_V2
    assert not (root / "alpha" / "__files__" / "report.md").exists()


def test_save_text_only_space_still_writes_v1(tmp_path):
    root = _text_space(tmp_path)
    loaded = B.load_space(str(root))
    B.save_space(loaded.model, str(root), page_paths=loaded.page_paths)
    manifest = _manifest(root)
    assert manifest["schema"] == L.FILES_SCHEMA_V1
    assert "storage" not in manifest["files"][0]
    # 没有对象区目录（文本域不产生字节池）
    assert not (root / "alpha" / "__files__" / "objects").exists()
    assert loaded.model.files[fsfix.FILE_ID].storage == STORAGE_TEXT


def test_save_objects_does_not_touch_other_pages(tmp_path):
    root, page_paths, model = _objects_model(tmp_path)
    B.save_space(model, str(root), page_paths=page_paths, blobs={fsfix.FILE_ID: fsfix.REPORT_BYTES})
    assert O.inventory(str(root), "alpha") != ()
    assert O.inventory(str(root), "") == ()
    assert O.inventory(str(root), "gamma") == ()


def test_put_file_and_transfer_file_preserve_objects_storage(tmp_path):
    """P3-4：core 命令不得把 `storage=objects` 静默降级回 text。"""

    _root, _paths, model = _objects_model(tmp_path)
    record = model.files[fsfix.FILE_ID]

    updated, _receipt = cmds.apply_command(
        model,
        cmds.PutFile(
            owner_page_id=record.owner_page_id,
            filename=record.filename,
            media_type=record.media_type,
            size=record.size,
            sha256=record.sha256,
            file_id=record.file_id,
            locations=record.locations,
            locations_note=record.locations_note,
        ),
    )
    assert updated.files[record.file_id].storage == STORAGE_OBJECTS

    moved, _receipt = cmds.apply_command(
        updated,
        cmds.TransferFile(file_id=record.file_id, new_owner_page_id=fsfix.BETA_ID),
    )
    assert moved.files[record.file_id].storage == STORAGE_OBJECTS
    assert moved.files[record.file_id].owner_page_id == fsfix.BETA_ID


def test_unknown_storage_value_is_rejected_by_core_model():
    from arca_wiki.core.content.file import validate_file

    record = sm.FileRecord(
        file_id="file_x",
        owner_page_id=fsfix.ROOT_ID,
        filename="x.bin",
        media_type="application/octet-stream",
        size=3,
        sha256="0" * 64,
        revision="rev-1",
        locations=(),
        locations_note="n/a",
        storage="cloud",
    )
    assert {item.code for item in validate_file(record)} == {"invalid_storage"}
