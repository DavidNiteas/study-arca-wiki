"""skill 同源（P1.8）：模板渲染 + 戳哈希 + 注入 / 校验（三道防漂移）。

## 单一事实源

本 skill 只有**两个手写源**：

1. ``resources/skill-templates/arca-wiki/SKILL.md.tmpl``：骨架文本（stdlib
   ``string.Template`` 占位，**不引 jinja2**）；
2. 运行中的 typer 命令树：命令表与 ``commands_sha256`` 都从它 walk 出来。

``resources/skills/arca-wiki/SKILL.md`` 是**生成物**（``aw skill render --out``），
随 wheel 分发。``tests/test_skill_render.py`` 钉死「生成物 == 现场渲染」，
所以任何改了模板 / 命令面却没重新渲染的提交都会红。

## 三道防漂移（01 §2.1）

| 层 | 机制 | 落码 | 钉它的测试 |
|---|---|---|---|
| 构建期 | 渲染即戳：``commands_sha256`` / 两个版本号写进文案；生成物必须等于现场渲染 | :func:`render_skill` / :func:`render_report` | ``test_skill_render.py`` |
| 运行期 | 握手：``aw capabilities`` 的 ``protocol_version`` / ``skill.commands_sha256`` 与文案内戳比对 | :func:`stamps` + capabilities | ``test_skill_protocol.py`` |
| 导出期 | 校验：注入目标重算 ``content_sha256`` + 两个戳比对 + 索引结构 | :func:`verify` | ``test_skill_inject.py`` |

## 复用 forge 原语（不重造）

forge ``arca_forge.skills`` 的 ``inject`` / ``verify`` 绑死在它自己的包上
（``PACKAGE = "arca_forge"``，无 source 参数——见 ``docs/deviations-core.md`` P18-2），
所以本模块**复用它的定义**而不是它的流程：

* ``content_sha256_of``：唯一哈希定义（按 POSIX 相对路径排序，拼 ``relpath\\n字节数\\n字节``）；
* ``SKILL_META_FILENAME`` / ``SKILL_META_SCHEMA``：注入元数据文件名与 schema（跨工具可读）；
* ``collect_target_entries``：目标侧收集（含顶层元数据排除、大小写精确匹配）；
* ``validate_skill_name``：skill 名合法性；
* ``validate_skill_index``：索引清单结构校验（本 skill 暂无清单，接口留好）。

生成侧（从本包 resources 取模板 / 产物）与注入流程（渲染 → 写盘 → 元数据）在本模块，
调用语义与 forge 逐条对齐：既存默认拒绝、``--force`` 覆盖、大小写变体视为同一物理目录。

## 错误码口径（为什么是这三个）

* ``protocol_unsupported``（调用组，退出码 3）：协议版本失配 → **停手**，不执行任何命令；
* ``object_corrupt``（内部组，退出码 4）：内容哈希与注入记录不符 = 篡改 / 不完整；
* ``operation_conflict``（调用组，退出码 3）：skill 过期（命令面或模板变了）→ 重注入。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import string
from importlib.resources import files
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import Any, Sequence

import typer

from arca_forge import skills as forge_skills
from arca_forge.protocol import ErrorCode, ForgeError, error_payload, iso_now

from arca_wiki import PROTOCOL_VERSION, TOOL_ID, __version__
from arca_wiki.snapshot.canonical import canonical_json

#: 本库 skill 名（= 目录名，精确大小写）
SKILL_NAME = "arca-wiki"

#: 包名（``importlib.resources`` 入口；只用 ``files()``，不拼 ``__file__``）
PACKAGE = "arca_wiki"

#: 模板位置：``<pkg>/resources/skill-templates/arca-wiki/SKILL.md.tmpl``
TEMPLATE_PARTS = ("resources", "skill-templates", SKILL_NAME, "SKILL.md.tmpl")

#: 生成物位置：``<pkg>/resources/skills/arca-wiki/``
SKILLS_PARTS = ("resources", "skills")

#: 入口文件名（格式规范 v1）
ENTRY_NAME = "SKILL.md"

#: 命令面摘要的 schema 标签（格式变更时显式改它，而不是让哈希静默变化）
SURFACE_SCHEMA = "arca-wiki/commands/1"

#: 文案里的戳表键（顺序即比对报告顺序）
STAMP_KEYS = ("tool", "tool_version", "protocol_version", "commands_sha256")

#: 注入布局：布局名 → skills 根目录（相对 cwd 或 ``~`` 展开）
LAYOUTS: dict[str, str] = {
    "project": ".agents/skills",
    "user": "~/.agents/skills",
}

#: 布局的人话说明（help / capabilities / 报告共用）
LAYOUT_NOTES: dict[str, str] = {
    "project": "项目级：相对当前工作目录的 .agents/skills",
    "user": "用户全局：当前用户主目录下的 .agents/skills",
}

#: 遍历时固定的跳过目录（与 forge ``_SKIP_DIRS`` 同形）
_SKIP_DIRS = frozenset({"__pycache__"})

#: 从文案里读戳的行式：``| key | `value` |``
_STAMP_PATTERN = r"^\|\s*{key}\s*\|\s*`([^`]+)`\s*\|"


# ---------------------------------------------------------------------------
# 资源访问（importlib.resources 纪律，见 tech-deep-dive §2）
# ---------------------------------------------------------------------------


def _package_root() -> Traversable:
    """包根节点。"""

    return files(PACKAGE)


def _node(*parts: str) -> Traversable:
    node = _package_root()
    for part in parts:
        node = node.joinpath(part)
    return node


def _iter_node(node: Traversable, prefix: str = "") -> list[tuple[str, bytes]]:
    """手写递归收集 ``(posix_relpath, bytes)``（3.11 的 ``as_file(目录)`` 不可用）。

    顶层注入元数据不参与哈希（与 forge 同口径）；``__pycache__`` 跳过。
    """

    out: list[tuple[str, bytes]] = []
    for child in sorted(node.iterdir(), key=lambda item: item.name):
        if child.name in _SKIP_DIRS:
            continue
        relative = f"{prefix}/{child.name}" if prefix else child.name
        if child.is_dir():
            out.extend(_iter_node(child, relative))
        elif not (not prefix and child.name == forge_skills.SKILL_META_FILENAME):
            out.append((relative, child.read_bytes()))
    return out


def _read_template() -> str:
    """读模板文本（UTF-8；``read_text`` 的通用换行会把 CRLF 归一为 LF）。"""

    node = _node(*TEMPLATE_PARTS)
    try:
        return node.read_text(encoding="utf-8")
    except OSError as exc:
        raise ForgeError(
            ErrorCode.io_error,
            f"skill 模板不可读：{exc}",
            {"template": "/".join(TEMPLATE_PARTS)},
            status="unavailable",
        ) from exc


def packaged_entries() -> list[tuple[str, bytes]]:
    """包内**已提交**的生成物条目（缺失时返回空列表，由报告层判定 stale）。"""

    node = _node(*SKILLS_PARTS, SKILL_NAME)
    if not node.is_dir():
        return []
    return _iter_node(node)


# ---------------------------------------------------------------------------
# 命令面 walk（简化版 forge ``mcp_bridge.derive_surface``：全量、无白名单）
# ---------------------------------------------------------------------------


def _describe(command: Any) -> str:
    """命令的一句话说明（help 优先，回落 docstring；空白折叠）。"""

    text = (getattr(command, "help", None) or "").strip()
    if not text:
        callback = getattr(command, "callback", None)
        text = (getattr(callback, "__doc__", None) or "").strip()
    return " ".join(text.split())


def _type_name(annotation: Any) -> str:
    """注解 → 稳定的类型名（不掺 ``<class '...'>`` 这种 repr）。"""

    if annotation is None:
        return "str"
    name = getattr(annotation, "__name__", None)
    if isinstance(name, str):
        return name
    return str(annotation)


def _jsonable_default(value: Any) -> Any:
    """默认值 → JSON 可表示且跨平台稳定的形态。"""

    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Path):
        return value.as_posix()
    enum_value = getattr(value, "value", None)
    if isinstance(enum_value, (bool, int, float, str)):
        return enum_value
    return str(value)


def _param_row(param: Any) -> dict[str, Any]:
    descriptor = getattr(param, "type_descriptor", None)
    annotation = getattr(descriptor, "annotation", None) if descriptor else None
    kind = "argument" if getattr(param, "param_type_name", "option") == "argument" else "option"
    return {
        "name": str(getattr(param, "name", "")),
        "kind": kind,
        "flags": list(getattr(param, "opts", ()) or ()),
        "type": _type_name(annotation),
        "required": bool(getattr(param, "required", False)),
        "default": _jsonable_default(getattr(param, "default", None)),
        "multiple": bool(getattr(param, "multiple", False)),
        "is_flag": bool(getattr(param, "is_flag", False)),
        "help": (getattr(param, "help", None) or "").strip(),
    }


def command_surface(app: typer.Typer) -> list[dict[str, Any]]:
    """walk typer 命令树 → 命令面行（按命令名排序，确定性）。

    行形状 = skill 命令表的唯一事实源：``{name, summary, params[]}``。
    组判定走鸭子类型（``commands`` 字典即组），与 forge ``derive_surface`` 同法。
    """

    rows: list[dict[str, Any]] = []

    def walk(group: Any, path: tuple[str, ...]) -> None:
        for name, command in (getattr(group, "commands", {}) or {}).items():
            current = (*path, name)
            if getattr(command, "commands", None) is not None:
                walk(command, current)
                continue
            rows.append(
                {
                    "name": " ".join(current),
                    "summary": _describe(command),
                    "params": [_param_row(param) for param in getattr(command, "params", ())],
                }
            )

    walk(typer.main.get_command(app), ())
    rows.sort(key=lambda row: row["name"])
    return rows


def _surface_digest(surface: Sequence[dict[str, Any]]) -> str:
    """命令面的规范化 JSON（RFC 8785 JCS）→ SHA-256 裸小写 hex。"""

    payload = {"schema": SURFACE_SCHEMA, "commands": list(surface)}
    return hashlib.sha256(canonical_json(payload)).hexdigest()


def commands_sha256(app: typer.Typer) -> str:
    """当前命令面的 ``commands_sha256``（skill 文案里戳的就是它）。"""

    return _surface_digest(command_surface(app))


# ---------------------------------------------------------------------------
# 命令表（markdown 片段）
# ---------------------------------------------------------------------------


def _param_text(row: dict[str, Any]) -> str:
    if row["kind"] == "argument":
        label = f"`{row['name']}`"
    else:
        flags = " ".join(row["flags"]) or f"--{row['name'].replace('_', '-')}"
        label = f"`{flags}`"
    marks: list[str] = []
    if row["required"]:
        marks.append("必需")
    elif row["is_flag"]:
        marks.append("标志")
    marks.append(row["type"])
    return f"{label}: {'，'.join(marks)}"


def _command_table(surface: Sequence[dict[str, Any]]) -> str:
    """生成命令表（人类与代理共读；每行都是当前命令面的真身）。"""

    lines = ["| 命令 | 说明 | 参数 |", "|---|---|---|"]
    for row in surface:
        summary = row["summary"].replace("|", "\\|")
        params = "<br>".join(_param_text(param) for param in row["params"]) or "—"
        lines.append(f"| `aw {row['name']}` | {summary} | {params} |")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 渲染
# ---------------------------------------------------------------------------


def _values(surface: Sequence[dict[str, Any]]) -> dict[str, str]:
    return {
        "tool_id": TOOL_ID,
        "tool_version": __version__,
        "protocol_version": PROTOCOL_VERSION,
        "commands_sha256": _surface_digest(surface),
        "command_table": _command_table(surface),
    }


def render_skill(app: typer.Typer) -> str:
    """现场渲染 SKILL.md 文本（模板 + 命令面；未知占位即报错，不静默留空）。"""

    template = _read_template()
    values = _values(command_surface(app))
    try:
        return string.Template(template).substitute(values)
    except (KeyError, ValueError) as exc:
        raise ForgeError(
            ErrorCode.object_corrupt,
            f"skill 模板占位无法替换（模板与渲染器不同步）：{exc}",
            {"template": "/".join(TEMPLATE_PARTS), "keys": sorted(values)},
            status="invalid",
        ) from exc


def render_entries(app: typer.Typer) -> list[tuple[str, bytes]]:
    """渲染产物条目（当前只有入口文件；LF 字节，不经平台换行翻译）。"""

    return [(ENTRY_NAME, render_skill(app).encode("utf-8"))]


def render_report(
    app: typer.Typer,
    packaged: Sequence[tuple[str, bytes]] | None = None,
) -> dict[str, Any]:
    """构建期自检：现场渲染 vs 包内已提交产物。

    ``packaged`` 仅供测试注入（模拟「忘了重新渲染」）；生产调用省略。
    """

    entries = render_entries(app)
    digest = forge_skills.content_sha256_of(entries)
    current = packaged_entries() if packaged is None else list(packaged)
    packaged_digest = forge_skills.content_sha256_of(current) if current else None
    fresh = packaged_digest == digest
    if not fresh:
        reference = {rel for rel, _data in entries}
        actual = {rel for rel, _data in current}
        stale = {
            "missing": sorted(reference - actual),
            "extra": sorted(actual - reference),
            "hash_mismatch": sorted(
                rel
                for rel, data in entries
                for other_rel, other in current
                if rel == other_rel and data != other
            ),
        }
    else:
        stale = {"missing": [], "extra": [], "hash_mismatch": []}
    surface = command_surface(app)
    stamps = _values(surface)
    return {
        "skill_name": SKILL_NAME,
        "tool": TOOL_ID,
        "tool_version": __version__,
        "protocol_version": PROTOCOL_VERSION,
        "commands_sha256": stamps["commands_sha256"],
        "command_count": len(surface),
        "content_sha256": digest,
        "packaged_sha256": packaged_digest,
        "packaged_present": bool(current),
        "fresh": fresh,
        "stale": stale,
        "files": len(entries),
    }


# ---------------------------------------------------------------------------
# 目标目录解析（多目标布局）
# ---------------------------------------------------------------------------


def resolve_target(spec: str | Path | None) -> tuple[Path, str | None]:
    """``--target`` 取值 → ``(skills 根目录, 布局名或 None)``。

    优先级：**布局名优先**（``project`` / ``user``），其余一律当目录（相对路径按 cwd）。
    """

    text = "project" if spec is None or str(spec).strip() == "" else str(spec).strip()
    if text in LAYOUTS:
        relative = LAYOUTS[text]
        return Path(relative).expanduser().resolve(), text
    return Path(text).expanduser().resolve(), None


def _target_report(root: Path, layout: str | None) -> dict[str, Any]:
    return {
        "skills_root": str(root),
        "layout": layout,
        "layout_note": LAYOUT_NOTES.get(layout or "", "显式目录"),
    }


# ---------------------------------------------------------------------------
# 写盘原语（字节原样落盘；与 forge 同口径）
# ---------------------------------------------------------------------------


def _remove_path(path: Path) -> None:
    try:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()
    except OSError as exc:
        raise ForgeError(
            ErrorCode.io_error, f"删除既存目标失败（{path}）：{exc}", {"path": str(path)}
        ) from exc


def _write_entries(dest: Path, entries: Sequence[tuple[str, bytes]]) -> int:
    for relative, data in entries:
        target = dest.joinpath(*relative.split("/"))
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        except OSError as exc:
            raise ForgeError(
                ErrorCode.io_error, f"写入失败（{target}）：{exc}", {"path": str(target)}
            ) from exc
    return len(entries)


def _write_metadata(path: Path, payload: dict[str, Any]) -> None:
    """UTF-8 + 显式 LF（Windows 默认 CRLF 会让字节漂移）。"""

    text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    try:
        path.write_text(text, encoding="utf-8", newline="\n")
    except OSError as exc:
        raise ForgeError(
            ErrorCode.io_error, f"写入注入元数据失败（{path}）：{exc}", {"path": str(path)}
        ) from exc


def _case_key(path: Path) -> str:
    return os.path.normcase(str(path))


def _existing_victims(parent: Path, dest: Path) -> tuple[list[Path], list[str], bool]:
    """既存判定：精确名 / 大小写变体 / ``dest.exists()`` 任一成立即既存（forge 同口径）。

    返回 ``(物理受害者清单, 变体名清单, 是否大小写变体)``。
    """

    try:
        names = {child.name for child in parent.iterdir()} if parent.is_dir() else set()
        dest_exists = dest.exists()
    except OSError as exc:
        raise ForgeError(
            ErrorCode.io_error, f"读取目标目录失败（{parent}）：{exc}", {"path": str(parent)}
        ) from exc

    exact = SKILL_NAME in names
    variants = sorted(
        other for other in names if other != SKILL_NAME and other.casefold() == SKILL_NAME.casefold()
    )
    victims: dict[str, Path] = {}
    for name in variants:
        victims.setdefault(_case_key(parent / name), parent / name)
    if dest_exists:
        victims.setdefault(_case_key(dest), dest)
    for victim in victims.values():
        if not victim.is_dir():
            raise ForgeError(
                ErrorCode.io_error,
                f"目标路径已存在且不是目录：{victim}",
                {"target": str(victim), "kind": "not_a_directory"},
            )
    return list(victims.values()), variants, (not exact and bool(victims))


# ---------------------------------------------------------------------------
# 注入
# ---------------------------------------------------------------------------


def _metadata_payload(entries: Sequence[tuple[str, bytes]], commands: str) -> dict[str, Any]:
    return {
        "schema": forge_skills.SKILL_META_SCHEMA,
        "tool": TOOL_ID,
        "tool_version": __version__,
        "skill_name": SKILL_NAME,
        "protocol_version": PROTOCOL_VERSION,
        "content_sha256": forge_skills.content_sha256_of(entries),
        "commands_sha256": commands,
        "injected_at": iso_now(),
        "files": len(entries),
        # 溯源：这份 skill 是从哪个模板渲染的（排障用，不参与哈希）
        "rendered_from": "/".join(TEMPLATE_PARTS),
    }


def inject(target: str | Path | None, app: typer.Typer, *, force: bool = False) -> Any:
    """渲染并注入 ``<target>/arca-wiki/`` + 写 ``.forge-skill.json``。

    默认拒绝覆盖（升级语义要显式 ``--force``）；``--force`` 先删旧目录再写，
    避免残留文件污染 ``content_sha256``。
    """

    root, layout = resolve_target(target)
    entries = render_entries(app)
    digest = forge_skills.content_sha256_of(entries)
    commands = _values(command_surface(app))["commands_sha256"]
    dest = root / SKILL_NAME

    victims, variants, case_variant = _existing_victims(root, dest)
    warnings: list[str] = []
    if case_variant:
        warnings.append(
            "目标为大小写变体目录，物理上为同一目录（大小写不敏感 FS，如 Windows）"
        )
    if victims and not force:
        return _result(
            "rejected",
            {
                "skill_name": SKILL_NAME,
                "target": str(dest),
                "content_sha256": digest,
                "commands_sha256": commands,
                "files": len(entries),
                "case_variant": case_variant,
                "existing": [victim.name for victim in victims],
                **_target_report(root, layout),
            },
            error=error_payload(
                ErrorCode.target_not_empty,
                f"目标已存在：{dest}（升级/覆盖请显式使用 --force）",
                {
                    "target": str(dest),
                    "case_variant": case_variant,
                    "existing": [victim.name for victim in victims],
                },
            ),
            warnings=warnings,
        )

    for victim in victims:
        _remove_path(victim)

    try:
        dest.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ForgeError(
            ErrorCode.io_error, f"创建目标目录失败（{dest}）：{exc}", {"path": str(dest)}
        ) from exc

    file_count = _write_entries(dest, entries)
    metadata = _metadata_payload(entries, commands)
    _write_metadata(dest / forge_skills.SKILL_META_FILENAME, metadata)

    packaged = packaged_entries()
    package_fresh = (
        forge_skills.content_sha256_of(packaged) == digest if packaged else False
    )
    if not package_fresh:
        warnings.append(
            "包内生成物与现场渲染不一致（构建期产物过期）：请跑 aw skill render --out 重新生成并提交"
        )

    return _result(
        "committed",
        {
            "skill_name": SKILL_NAME,
            "target": str(dest),
            "files": file_count,
            "content_sha256": digest,
            "commands_sha256": commands,
            "overwritten": bool(victims),
            "case_variant": case_variant,
            "package_fresh": package_fresh,
            "metadata": metadata,
            **_target_report(root, layout),
        },
        warnings=warnings,
    )


# ---------------------------------------------------------------------------
# 校验（导出期防漂移）
# ---------------------------------------------------------------------------


def stamps(text: str) -> dict[str, str | None]:
    """从 skill 文案读四个戳（缺项 → None，由校验层报出来）。"""

    out: dict[str, str | None] = {}
    for key in STAMP_KEYS:
        match = re.search(_STAMP_PATTERN.format(key=key), text, re.MULTILINE)
        out[key] = match.group(1) if match else None
    return out


def _result(
    status: str,
    result: dict[str, Any],
    *,
    error: dict[str, Any] | None = None,
    warnings: Sequence[str] = (),
) -> forge_skills.SkillResult:
    """组装 forge ``SkillResult``（回执封装层直接吃 status/result/error/warnings）。"""

    return forge_skills.SkillResult(
        status=status, result=result, error=error, warnings=list(warnings)
    )


def _entry_text(entries: Sequence[tuple[str, bytes]]) -> str:
    for relative, data in entries:
        if relative == ENTRY_NAME:
            return data.decode("utf-8", errors="replace")
    return ""


def verify(target: str | Path | None, app: typer.Typer) -> Any:
    """校验注入目标：内容哈希 + 协议戳 + 命令面戳 + 索引结构（四类结论分开报）。

    判定优先级（最具可操作性者先报）：
    协议失配（停手）＞ 内容不符（篡改/不完整）＞ 索引结构 ＞ 命令面过期。
    """

    root, layout = resolve_target(target)
    dest = root / SKILL_NAME
    base = {"skill_name": SKILL_NAME, "target": str(dest), **_target_report(root, layout)}

    if not dest.is_dir():
        return _result(
            "invalid",
            base,
            error=error_payload(
                ErrorCode.file_not_found, f"目标目录不存在：{dest}", {"target": str(dest)}
            ),
        )

    meta_path = dest / forge_skills.SKILL_META_FILENAME
    if not meta_path.is_file():
        return _result(
            "invalid",
            base,
            error=error_payload(
                ErrorCode.file_not_found,
                f"缺少注入元数据：{meta_path}",
                {"target": str(dest), "metadata": forge_skills.SKILL_META_FILENAME},
            ),
        )

    try:
        metadata = json.loads(meta_path.read_text(encoding="utf-8-sig"))
    except OSError as exc:
        return _result(
            "unavailable",
            base,
            error=error_payload(
                ErrorCode.io_error, f"注入元数据不可读：{exc}", {"metadata": str(meta_path)}
            ),
        )
    except ValueError as exc:
        return _result(
            "invalid",
            base,
            error=error_payload(
                ErrorCode.object_corrupt, f"注入元数据不可解析：{exc}", {"metadata": str(meta_path)}
            ),
        )

    if not isinstance(metadata, dict) or metadata.get("schema") != forge_skills.SKILL_META_SCHEMA:
        recorded_schema = metadata.get("schema") if isinstance(metadata, dict) else metadata
        return _result(
            "invalid",
            base,
            error=error_payload(
                ErrorCode.schema_unsupported,
                f"注入元数据 schema 不受支持：{recorded_schema!r}",
                {"expected": forge_skills.SKILL_META_SCHEMA},
            ),
        )

    recorded_name = metadata.get("skill_name")
    if recorded_name != SKILL_NAME:
        return _result(
            "invalid",
            {**base, "recorded_skill_name": recorded_name},
            error=error_payload(
                ErrorCode.id_conflict,
                f"注入元数据 skill_name 不匹配：记录 {recorded_name!r} / 查询 {SKILL_NAME!r}",
                {"field": "skill_name", "expected": SKILL_NAME, "recorded": recorded_name},
            ),
        )

    recorded = metadata.get("content_sha256")
    if not isinstance(recorded, str) or not recorded:
        return _result(
            "invalid",
            base,
            error=error_payload(
                ErrorCode.object_corrupt,
                "注入元数据缺 content_sha256（无法证明目标内容未被改动）",
                {"metadata": str(meta_path)},
            ),
        )

    try:
        actual_entries = forge_skills.collect_target_entries(
            root, SKILL_NAME, status="unavailable"
        )
    except ForgeError as exc:
        return _result(exc.status, {**base, **exc.result}, error=exc.to_dict())

    actual = forge_skills.content_sha256_of(actual_entries)
    if not any(relative == ENTRY_NAME for relative, _data in actual_entries):
        return _result(
            "invalid",
            {**base, "content_sha256": actual, "recorded_sha256": recorded},
            error=error_payload(
                ErrorCode.object_corrupt,
                f"skill 入口文件缺失：{ENTRY_NAME}（这是本 skill 的唯一入口；重注入可修复）",
                {"detail_code": "entry_missing", "target": str(dest)},
            ),
        )
    baked = stamps(_entry_text(actual_entries))
    surface = command_surface(app)
    live_commands = _surface_digest(surface)
    fresh = forge_skills.content_sha256_of(render_entries(app))

    recorded_files = metadata.get("files")
    checks: dict[str, str] = {
        "content": "match" if actual == recorded else "mismatch",
        "protocol": "match" if baked["protocol_version"] == PROTOCOL_VERSION else "mismatch",
        "commands": "match" if baked["commands_sha256"] == live_commands else "outdated",
        "render": "match" if fresh == actual else "stale",
    }
    if recorded_files is not None and recorded_files != len(actual_entries):
        checks["files"] = "mismatch"

    index_report = forge_skills.validate_skill_index(actual_entries, expected_name=SKILL_NAME)
    if not index_report.ok:
        checks["skill_index"] = "invalid"

    payload: dict[str, Any] = {
        **base,
        "content_sha256": actual,
        "recorded_sha256": recorded,
        "commands_sha256": baked["commands_sha256"],
        "live_commands_sha256": live_commands,
        "tool_version": baked["tool_version"],
        "live_tool_version": __version__,
        "protocol_version": baked["protocol_version"],
        "live_protocol_version": PROTOCOL_VERSION,
        "files": len(actual_entries),
        "recorded_files": recorded_files,
        "checks": checks,
        "injected_at": metadata.get("injected_at"),
        "verified_at": iso_now(),
        "skill_index": {
            "present": index_report.present,
            "topic_count": index_report.topic_count,
        },
    }

    if checks["protocol"] != "match":
        return _result(
            "invalid",
            payload,
            error=error_payload(
                ErrorCode.protocol_unsupported,
                "协议版本失配（停手）：skill 固化 protocol_version="
                f"{baked['protocol_version']!r}，当前工具是 {PROTOCOL_VERSION!r}；"
                "先重装工具并 aw skill inject --force 重注入，再开工",
                {
                    "detail_code": "protocol_mismatch",
                    "skill_protocol_version": baked["protocol_version"],
                    "tool_protocol_version": PROTOCOL_VERSION,
                },
            ),
        )

    if checks["content"] != "match":
        return _result(
            "invalid",
            payload,
            error=error_payload(
                ErrorCode.object_corrupt,
                f"content_sha256 不一致：记录 {recorded} / 实际 {actual}",
                {
                    "detail_code": "content_sha256_mismatch",
                    "recorded": recorded,
                    "actual": actual,
                    "target": str(dest),
                },
            ),
        )

    if checks.get("files") == "mismatch":
        return _result(
            "invalid",
            payload,
            error=error_payload(
                ErrorCode.object_corrupt,
                f"注入元数据 files 记录 {recorded_files} / 实际 {len(actual_entries)}",
                {"detail_code": "files_mismatch", "target": str(dest)},
            ),
        )

    if not index_report.ok:
        schema_level = {problem["kind"] for problem in index_report.problems} & {
            "unparsable",
            "not_object",
            "schema",
        }
        return _result(
            "invalid",
            payload,
            error=error_payload(
                ErrorCode.schema_unsupported if schema_level else ErrorCode.object_corrupt,
                f"{forge_skills.SKILL_INDEX_FILENAME} 结构不符（{len(index_report.problems)} 项）",
                {
                    "detail_code": "skill_index_mismatch",
                    "problems": list(index_report.problems),
                    "target": str(dest),
                },
            ),
        )

    if checks["commands"] != "match" or checks["render"] != "match":
        reason = "命令面已变" if checks["commands"] != "match" else "模板已变"
        return _result(
            "invalid",
            payload,
            error=error_payload(
                ErrorCode.operation_conflict,
                f"skill 过期（skill_outdated）：{reason}，目标 skill 不是当前工具的投影；"
                "请 aw skill inject --force 重注入",
                {
                    "detail_code": "skill_outdated",
                    "skill_commands_sha256": baked["commands_sha256"],
                    "tool_commands_sha256": live_commands,
                    "target": str(dest),
                },
            ),
        )

    return _result("ok", payload)


# ---------------------------------------------------------------------------
# 构建期写盘（aw skill render --out）
# ---------------------------------------------------------------------------


def render_to(out_dir: str | Path, app: typer.Typer) -> dict[str, Any]:
    """把现场渲染写进 ``<out_dir>/arca-wiki/``（生成物，覆盖写）。"""

    entries = render_entries(app)
    dest = Path(out_dir).expanduser().resolve() / SKILL_NAME
    before: dict[str, bytes] = {}
    if dest.is_dir():
        before = dict(_node_paths(dest))
    _write_entries(dest, entries)
    after = dict(entries)
    digest = forge_skills.content_sha256_of(entries)
    packaged = packaged_entries()
    packaged_digest = forge_skills.content_sha256_of(packaged) if packaged else None
    surface = command_surface(app)
    values = _values(surface)
    return {
        "skill_name": SKILL_NAME,
        "target": str(dest),
        "files": len(entries),
        "changed": before != after,
        "content_sha256": digest,
        "commands_sha256": values["commands_sha256"],
        "tool_version": __version__,
        "protocol_version": PROTOCOL_VERSION,
        "packaged_sha256": packaged_digest,
        "package_fresh": packaged_digest == digest,
    }


def _node_paths(root: Path) -> Sequence[tuple[str, bytes]]:
    """本地目录 → ``(posix_relpath, bytes)``（与 ``_iter_node`` 同口径）。"""

    out: list[tuple[str, bytes]] = []
    for path in sorted(root.rglob("*"), key=lambda item: item.as_posix()):
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        if any(part in _SKIP_DIRS for part in relative.split("/")):
            continue
        if "/" not in relative and relative == forge_skills.SKILL_META_FILENAME:
            continue
        out.append((relative, path.read_bytes()))
    out.sort(key=lambda item: item[0])
    return out


__all__ = [
    "LAYOUTS",
    "LAYOUT_NOTES",
    "SKILL_NAME",
    "command_surface",
    "commands_sha256",
    "inject",
    "packaged_entries",
    "render_entries",
    "render_report",
    "render_skill",
    "render_to",
    "resolve_target",
    "stamps",
    "verify",
]
