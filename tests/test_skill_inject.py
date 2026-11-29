"""P1.8 注入 / 导出期防漂移：多目标布局 + `.forge-skill.json` + 篡改检出。

判据全部落在**磁盘事实**上（不信任被测写入面自证）：

* 注入后重算 `content_sha256` 必须等于元数据记录；
* 改一个字节 → `content_sha256_mismatch`（退出码 4 档）；
* 元数据缺失 / schema 不符 / skill_name 跨名 → 各自独立错误码；
* forge 自己的 `verify()` 能读我们写的元数据（复用不重造的证据）。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from arca_forge import skills as forge_skills
from arca_wiki import skillpack
from arca_wiki.cli import app

SKILL_DIR = skillpack.SKILL_NAME


def _inject(target, **kwargs):
    return skillpack.inject(str(target), app, **kwargs)


def _dest(target) -> Path:
    return Path(target) / SKILL_DIR


def _target_digest(target) -> str:
    return forge_skills.content_sha256_of(forge_skills.collect_target_entries(target, SKILL_DIR))


def _metadata(target) -> dict:
    return json.loads((_dest(target) / forge_skills.SKILL_META_FILENAME).read_text(encoding="utf-8"))


def _write_metadata(target, payload: dict) -> None:
    path = _dest(target) / forge_skills.SKILL_META_FILENAME
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")


# ---------------------------------------------------------------------------
# 注入
# ---------------------------------------------------------------------------


def test_inject_writes_entry_and_metadata(tmp_path):
    result = _inject(tmp_path)

    assert result.status == "committed"
    assert result.error is None
    payload = result.result
    assert payload["skill_name"] == SKILL_DIR
    assert payload["files"] == 1
    assert payload["overwritten"] is False
    assert (_dest(tmp_path) / "SKILL.md").is_file()
    assert (_dest(tmp_path) / forge_skills.SKILL_META_FILENAME).is_file()


def test_inject_content_sha256_matches_target_bytes(tmp_path):
    payload = _inject(tmp_path).result

    assert payload["content_sha256"] == _target_digest(tmp_path)
    assert _metadata(tmp_path)["content_sha256"] == payload["content_sha256"]


def test_inject_metadata_is_forge_schema(tmp_path):
    _inject(tmp_path)
    metadata = _metadata(tmp_path)

    # 与 forge 同 schema：别的工具（af）也能读这份元数据
    assert metadata["schema"] == "forge.skill-meta/1"
    assert metadata["tool"] == "study-arca-wiki"
    assert metadata["protocol_version"] == skillpack.PROTOCOL_VERSION
    assert metadata["commands_sha256"] == skillpack.commands_sha256(app)
    assert metadata["rendered_from"].endswith("SKILL.md.tmpl")


def test_inject_rejects_existing_target_without_force(tmp_path):
    _inject(tmp_path)
    before = (_dest(tmp_path) / "SKILL.md").read_bytes()

    result = _inject(tmp_path)

    assert result.status == "rejected"
    assert result.error["code"] == "target_not_empty"
    assert result.result["existing"] == [SKILL_DIR]
    assert (_dest(tmp_path) / "SKILL.md").read_bytes() == before


def test_inject_force_restores_tampered_content(tmp_path):
    _inject(tmp_path)
    canonical = (_dest(tmp_path) / "SKILL.md").read_bytes()
    (_dest(tmp_path) / "SKILL.md").write_bytes(canonical + b"\nhand edit\n")
    assert _target_digest(tmp_path) != _metadata(tmp_path)["content_sha256"]

    result = _inject(tmp_path, force=True)

    assert result.status == "committed"
    assert result.result["overwritten"] is True
    assert (_dest(tmp_path) / "SKILL.md").read_bytes() == canonical
    assert _target_digest(tmp_path) == result.result["content_sha256"]


def test_inject_leaves_sibling_files_untouched(tmp_path):
    (tmp_path / "notes.txt").write_text("keep me", encoding="utf-8")

    _inject(tmp_path)

    assert (tmp_path / "notes.txt").read_text(encoding="utf-8") == "keep me"
    assert sorted(item.name for item in tmp_path.iterdir()) == [SKILL_DIR, "notes.txt"]


@pytest.mark.skipif(os.name != "nt", reason="大小写变体只在大小写不敏感 FS（Windows）上物理同一")
def test_inject_treats_case_variant_directory_as_existing(tmp_path):
    variant = tmp_path / "Arca-Wiki"
    variant.mkdir()
    (variant / "SKILL.md").write_text("# 手改过的旧版本\n", encoding="utf-8")

    result = _inject(tmp_path)

    assert result.status == "rejected"
    assert result.error["code"] == "target_not_empty"
    assert result.result["case_variant"] is True
    assert any("大小写变体" in warning for warning in result.warnings)
    # 拒绝路径一个字节都不写
    assert (variant / "SKILL.md").read_text(encoding="utf-8") == "# 手改过的旧版本\n"


# ---------------------------------------------------------------------------
# 多目标布局
# ---------------------------------------------------------------------------


def test_project_layout_resolves_under_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    result = skillpack.inject(None, app)  # 缺省 = project

    assert result.status == "committed"
    assert result.result["layout"] == "project"
    assert Path(result.result["target"]) == (tmp_path / ".agents" / "skills" / SKILL_DIR).resolve()


def test_user_layout_resolves_under_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))

    assert skillpack.resolve_target("user") == (
        (tmp_path / ".agents" / "skills").resolve(),
        "user",
    )


def test_explicit_directory_target_has_no_layout(tmp_path):
    target = tmp_path / "custom-skills"

    assert skillpack.resolve_target(str(target)) == (target.resolve(), None)

    result = _inject(target)
    assert result.status == "committed"
    assert result.result["layout"] is None
    assert (_dest(target) / "SKILL.md").is_file()


def test_layout_names_are_documented(tmp_path):
    assert set(skillpack.LAYOUTS) == {"project", "user"}
    assert set(skillpack.LAYOUT_NOTES) == set(skillpack.LAYOUTS)


# ---------------------------------------------------------------------------
# 校验（导出期）
# ---------------------------------------------------------------------------


def test_verify_ok_after_inject(tmp_path):
    _inject(tmp_path)

    result = skillpack.verify(tmp_path, app)

    assert result.status == "ok"
    assert result.error is None
    checks = result.result["checks"]
    assert checks == {"content": "match", "protocol": "match", "commands": "match", "render": "match"}
    assert result.result["content_sha256"] == result.result["recorded_sha256"]


def test_verify_detects_tampering(tmp_path):
    _inject(tmp_path)
    path = _dest(tmp_path) / "SKILL.md"
    path.write_bytes(path.read_bytes() + b"\n")

    result = skillpack.verify(tmp_path, app)

    assert result.status == "invalid"
    assert result.error["code"] == "object_corrupt"
    assert result.error["details"]["detail_code"] == "content_sha256_mismatch"
    assert result.result["checks"]["content"] == "mismatch"


def test_verify_missing_target(tmp_path):
    result = skillpack.verify(tmp_path / "nope", app)

    assert result.status == "invalid"
    assert result.error["code"] == "file_not_found"


def test_verify_missing_metadata(tmp_path):
    _inject(tmp_path)
    (_dest(tmp_path) / forge_skills.SKILL_META_FILENAME).unlink()

    result = skillpack.verify(tmp_path, app)

    assert result.status == "invalid"
    assert result.error["code"] == "file_not_found"
    assert result.error["details"]["metadata"] == forge_skills.SKILL_META_FILENAME


def test_verify_metadata_name_mismatch(tmp_path):
    _inject(tmp_path)
    metadata = _metadata(tmp_path)
    metadata["skill_name"] = "some-other-skill"
    _write_metadata(tmp_path, metadata)

    result = skillpack.verify(tmp_path, app)

    assert result.status == "invalid"
    assert result.error["code"] == "id_conflict"


def test_verify_metadata_schema_unsupported(tmp_path):
    _inject(tmp_path)
    metadata = _metadata(tmp_path)
    metadata["schema"] = "forge.skill-meta/9"
    _write_metadata(tmp_path, metadata)

    result = skillpack.verify(tmp_path, app)

    assert result.status == "invalid"
    assert result.error["code"] == "schema_unsupported"


def test_verify_metadata_unparsable(tmp_path):
    _inject(tmp_path)
    (_dest(tmp_path) / forge_skills.SKILL_META_FILENAME).write_text("{not json", encoding="utf-8")

    result = skillpack.verify(tmp_path, app)

    assert result.status == "invalid"
    assert result.error["code"] == "object_corrupt"


def test_verify_missing_entry_file_reports_entry_missing(tmp_path):
    """入口文件被删（元数据还在）→ 报 entry_missing，而不是含糊的「协议失配」。"""

    _inject(tmp_path)
    (_dest(tmp_path) / "SKILL.md").unlink()
    _write_metadata(tmp_path, _metadata(tmp_path))

    result = skillpack.verify(tmp_path, app)

    assert result.status == "invalid"
    assert result.error["code"] == "object_corrupt"
    assert result.error["details"]["detail_code"] == "entry_missing"


def test_verify_files_count_mismatch(tmp_path):
    """内容哈希对得上、但元数据 files 计数自相矛盾 → 单独报 files_mismatch。"""

    _inject(tmp_path)
    metadata = _metadata(tmp_path)
    metadata["files"] = 7
    _write_metadata(tmp_path, metadata)

    result = skillpack.verify(tmp_path, app)

    assert result.status == "invalid"
    assert result.error["code"] == "object_corrupt"
    assert result.error["details"]["detail_code"] == "files_mismatch"
    assert result.result["checks"]["files"] == "mismatch"


# ---------------------------------------------------------------------------
# 复用证据：forge 的 verify 能读我们的注入
# ---------------------------------------------------------------------------


def test_forge_verify_reads_our_injection(tmp_path):
    """取证：元数据 schema 与哈希定义都和 forge 一致（forge 源侧不可见也不影响目标侧结论）。"""

    _inject(tmp_path)

    result = forge_skills.verify(SKILL_DIR, tmp_path)

    assert result.status == "ok"
    assert result.result["source_sha256"] is None  # forge 包里没有这个 skill，源侧不可见
    assert result.result["content_sha256"] == _metadata(tmp_path)["content_sha256"]
