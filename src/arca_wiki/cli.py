"""arca-wiki CLI：物理操作与读取面，全部走 forge 惯法。

协议纪律（01 §2.6 L3 / forge `typer_ext`）：

* 每个命令**只向 stdout 写一行 JSON 回执**（`forge.cli-receipt/1`）；诊断走 stderr；
* 状态词表沿用 Adapter 契约：写 `committed/rejected/indeterminate/partial`，读 `ok/unavailable/invalid`；
* 退出码四档由 forge 映射：0 成功 / 1 拒绝 / 2 部分未知 / 3 调用错 / 4 内部或损坏；
* 命令函数一律 `(status, result)` 返回；域内异常由 :func:`cli_errors` 翻译成 forge 错误码。

设计约束（本批）：

- 命令主体 ≤20 行，业务全部落在 adapters 的公开函数上；
- **可派生**：参数与动作一一对应，MCP 桥将来只做白名单派生；
- **Space 级存储命令已退役**（version-chain 1.3.0）：`snapshot` / `gc` / `pin` 三个子命令组
  已删除（`snapshot/` 包本身保留为纯语义投影，供完整性判定复用）；版本 = 项目 git commit。

"""

from __future__ import annotations

import functools
import hashlib
from pathlib import Path
from typing import Any, Callable

import typer

from arca_forge.protocol import RECEIPT_SCHEMA, ErrorCode, ForgeError
from arca_forge.typer_ext import receipt_command, run_app

from arca_wiki import PROTOCOL_VERSION, TOOL_ID, __version__
from arca_wiki import fsops
from arca_wiki import skillpack
from arca_wiki.adapters.filesystem import backend, layout, objects
from arca_wiki.adapters.filesystem.errors import AdapterRejected, LoadResult, StructureError
from arca_wiki.core.content import ast
from arca_wiki.core.content.page import PROFILE_PLAIN, PROFILE_RICH
from arca_wiki.core.errors import InvalidId
from arca_wiki.core.identity.ids import validate_space_id
from arca_wiki.core.space.invariants import validate_space

#: 新 Space 的根 PageId（与物理层 `init_space` 的默认同形；一个 Space 单根）
ROOT_PAGE_ID = "page_root"

#: forge 词表全集（用于判断域内码是否需要替换成词表内码以得到正确退出码）
_KNOWN_FORGE_CODES = frozenset(code.value for code in ErrorCode)

#: `aw file copy-out` 的「未拉取 LFS 指针」专用码：适配器码（`E_*`）不在 forge 词表内，
#: 这里做**唯一映射**到对外 JSON 码；值已被测试锁定（`test_file_copy_out_pointer_*`），改动需同步。
CLI_CODE_OBJECT_NOT_FETCHED = "object_not_fetched"

#: 适配器错误码 → CLI 对外错误码（一处登记，命令体只查表）。
_ADAPTER_ERROR_CODES: dict[str, str] = {
    fsops.E_PATH_MISSING: ErrorCode.object_missing.value,
    objects.E_OBJECT_NOT_FETCHED: CLI_CODE_OBJECT_NOT_FETCHED,
    objects.E_OBJECT_CORRUPT: ErrorCode.object_corrupt.value,
}


# ---------------------------------------------------------------------------
# 域内异常 → forge 错误码（唯一映射点）
# ---------------------------------------------------------------------------


def cli_errors(fn: Callable[..., Any]) -> Callable[..., Any]:
    """把各层域内异常翻译成 :class:`ForgeError`（保持签名，便于 typer 派生参数）。"""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except ForgeError:
            raise
        except AdapterRejected as exc:
            details: dict[str, Any] = {"object_id": exc.object_id}
            detail_code = getattr(exc, "detail_code", None)
            if detail_code:
                details["detail_code"] = detail_code
            if exc.published:
                details["published"] = list(exc.published)
            code = exc.code
            # 词表外的域内码（如 write_indeterminate）不能直接透传：未知码会按「保守」映射到
            # 退出码 4，而部分发布/混合态的语义是「部分未知」→ 必须落 2。
            if code not in _KNOWN_FORGE_CODES:
                details["detail_code"] = code
                code = (
                    ErrorCode.invalid_tree
                    if exc.status in ("rejected", "indeterminate", "partial")
                    else ErrorCode.io_error
                )
            raise ForgeError(code, exc.message, details, status=exc.status, warnings=exc.hints) from exc
        except StructureError as exc:  # pragma: no cover - StructureError 是 AdapterRejected 子类
            raise ForgeError(
                exc.code, exc.message, {"detail_code": exc.detail_code, "object_id": exc.subject}
            ) from exc

    return wrapper


# ---------------------------------------------------------------------------
# 公共助手（路径 / 读取 / 错误）
# ---------------------------------------------------------------------------


def _root(directory: str) -> str:
    return fsops.strip_long_prefix(str(directory))


def _load(directory: str, **kwargs: Any) -> LoadResult:
    kwargs.setdefault("allow_hardlinks", _ALLOW_HARDLINKS["value"])
    return backend.load_space(_root(directory), **kwargs)


def _usable(result: LoadResult) -> Any:
    """读命令的统一前置：树不可用就拒绝（不拿半棵树冒充有效快照）。"""

    if result.model is None or result.errors:
        detail = "; ".join(f"{item.code}: {item.message}" for item in result.errors[:5])
        raise ForgeError(
            ErrorCode.invalid_tree,
            f"物理树不可用（{len(result.errors)} 条结构错误）：{detail}",
        )
    return result.model


def _page(model: Any, page_id: str) -> Any:
    record = model.pages.get(page_id)
    if record is None:
        raise ForgeError(ErrorCode.page_not_found, f"页不存在：{page_id}", {"page_id": page_id})
    return record


def _page_row(record: Any, path: str) -> dict[str, Any]:
    return {
        "page_id": record.page_id,
        "parent_id": record.parent_id,
        "order": record.order,
        "title": record.title,
        "content_profile": record.content_profile,
        "path": path,
        "file_ids": list(record.file_ids),
        "aliases": list(record.aliases),
        "generated": bool(getattr(record, "generated", False)),
    }


# ---------------------------------------------------------------------------
# 应用与命令组
# ---------------------------------------------------------------------------

app = typer.Typer(
    add_completion=False,
    no_args_is_help=False,
    help="arca-wiki CLI：Space/Page/Content/File/Verify/Skill 物理操作面",
)

#: 全局开关：`aw --allow-hardlinks ...` 时放行对象区的字节共享形态（dedup 项目）。
#: 承载层不读业务配置；是不是 dedup 由 arca 侧按模式注入，CLI 手用时显式给开关。
_ALLOW_HARDLINKS: dict[str, bool] = {"value": False}


@app.callback()
def _global_options(
    allow_hardlinks: bool = typer.Option(
        False,
        "--allow-hardlinks",
        help=(
            "放行对象区的字节共享形态（CoW 克隆 / 硬链接，nlink>1）。lfs-dedup 项目需要；"
            "承载层不读 record.json，由调用方显式注入（仅 macOS/Linux 有 dedup）"
        ),
    ),
) -> None:
    _ALLOW_HARDLINKS["value"] = bool(allow_hardlinks)
space_app = typer.Typer(add_completion=False, no_args_is_help=True, help="Space 生命周期")
page_app = typer.Typer(add_completion=False, no_args_is_help=True, help="页读取")
content_app = typer.Typer(add_completion=False, no_args_is_help=True, help="正文权威读取")
file_app = typer.Typer(add_completion=False, no_args_is_help=True, help="文件清单与字节取出")
skill_app = typer.Typer(
    add_completion=False, no_args_is_help=True, help="skill 同源：渲染 / 注入 / 校验（三道防漂移）"
)

for _sub, _name in (
    (space_app, "space"),
    (page_app, "page"),
    (content_app, "content"),
    (file_app, "file"),
    (skill_app, "skill"),
):
    app.add_typer(_sub, name=_name)


# ---------------------------------------------------------------------------
# 握手面
# ---------------------------------------------------------------------------


@app.command("version")
@receipt_command("version")
def version() -> tuple[str, dict]:
    """工具版本信息。"""

    return "ok", {"tool": TOOL_ID, "version": __version__}


@app.command("capabilities")
@receipt_command("capabilities")
def capabilities() -> tuple[str, dict]:
    """能力声明（forge 协议握手入口；含 skill 同源握手块）。"""

    return "ok", _capabilities_payload()


#: 能力声明正文（模块常量 = 单一事实源；命令体只负责产出回执）
_CAPABILITIES: dict[str, Any] = {
    "tool": TOOL_ID,
    "version": __version__,
    "protocol_version": PROTOCOL_VERSION,
    "receipt_schema": RECEIPT_SCHEMA,
    "modules": {
        "core": "implemented",
        "adapters.filesystem": "implemented",
        "snapshot": "implemented",
        "cli": "implemented",
        "skill": "implemented",
    },
    "commands": [
        "space init",
        "space inspect",
        "page list",
        "page get",
        "content read",
        "file list",
        "file copy-out",
        "verify",
        "skill render",
        "skill inject",
        "skill verify",
    ],
    # MCP 桥派生时按此清单排除不可逆/人工确认动作（01 §2.6）
    # 1.3.0：Space 级存储命令（snapshot/gc/pin）退役后没有不可逆命令面。
    "irreversible": [],
}


def _capabilities_payload() -> dict[str, Any]:
    """能力面 = 静态声明 + 现场算出的 skill 握手块（命令面摘要不手写第二份）。

    运行期防漂移的机器判定就在这一块：代理拿 `skill.commands_sha256` 与 skill 文案里的
    戳比对，相等才继续（01 §2.1 三道防漂移·运行期）。
    """

    payload: dict[str, Any] = dict(_CAPABILITIES)
    payload["skill"] = {
        "name": skillpack.SKILL_NAME,
        "commands_sha256": skillpack.commands_sha256(app),
        "layouts": dict(skillpack.LAYOUTS),
    }
    return payload


# ---------------------------------------------------------------------------
# space
# ---------------------------------------------------------------------------


def _space_id_for(name: str, root: str) -> str:
    """`--name`/目录名 → 合法 `space_id`。

        规则：名字先 `slugify` 规范化；不带 `space_` 前缀的补上；**已带前缀的保留原样**
        但仍过 `validate_space_id`（非法字符 → `usage_error`，不静默改写用户给的 ID）。
        
    """

    raw = (name or Path(root).name or "").strip()
    if raw.startswith("space_"):
        candidate = raw
    else:
        slug = fsops.slugify_title(raw)
        if not slug:  # 非 ASCII 名字：slugs 丢弃后无可用字符 → 稳定短哈希兜底
            slug = "s" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
        candidate = f"space_{slug}"
    try:
        return validate_space_id(candidate)
    except InvalidId as exc:
        raise ForgeError(
            ErrorCode.usage_error,
            f"space_id 非法：{exc}",
            {"space_id": candidate, "detail_code": "invalid_space_id"},
        ) from exc


def _space_init(directory: str, name: str, force: bool) -> dict[str, Any]:
    """`space init` 的实现体：身份规范化 + 拒绝覆盖 + 布局初始化 + gitignore 状态。"""

    root = _root(directory)
    meta_path = Path(root) / layout.SPACE_DIR / layout.SPACE_META_NAME
    if meta_path.exists() and not force:
        raise ForgeError(
            ErrorCode.target_not_empty,
            f"目录已是 Space（{layout.space_meta_rel()} 在场），拒绝覆盖；"
            "重建必需文件请显式 --force",
            {"path": root},
        )
    report: dict[str, Any] = {}
    meta = backend.init_space(
        root,
        space_id=_space_id_for(name, root),
        root_page_id=ROOT_PAGE_ID,
        force=force,
        gitignore_report=report,
    )
    payload: dict[str, Any] = {
        "space_ref": root,
        "space_id": meta.space_id,
        "root_page_id": meta.root_page_id,
        "default_content_profile": meta.default_content_profile,
        "paths": [
            layout.space_meta_rel(),
            layout.page_meta_rel(""),
            layout.plain_body_rel(""),
        ],
        "gitignore": report.get("status", "kept"),
        "gitignore_added": list(report.get("added", [])),
    }
    if force:
        payload["forced"] = True
    return payload


@space_app.command("init")
@receipt_command("space init")
@cli_errors
def space_init(
    directory: str = typer.Argument(..., help="Space 根目录（不存在则创建）"),
    name: str = typer.Option("", "--name", help="space_id 候选（自动补 space_ 前缀）"),
    force: bool = typer.Option(
        False,
        "--force",
        help="目标目录已有文件时仍初始化（只写 Space 必需文件，不动其它文件）",
    ),
) -> tuple[str, dict]:
    """布局初始化（`.wiki/space.json` + 根页）+ `.gitignore` 增量补齐（受管规则缺则追加，用户行保留）。"""

    return "committed", _space_init(directory, name, force)


@space_app.command("inspect")
@receipt_command("space inspect")
@cli_errors
def space_inspect(directory: str = typer.Argument(..., help="Space 根目录")) -> tuple[str, dict]:
    """能力声明直出（契约 Adapter §1：接口存在 ≠ 当前可用；space_id 非法即不可用）。"""

    capability = backend.inspect(_root(directory))
    if capability.usable:
        status = "ok"
    elif capability.has_space_meta and not capability.space_id_valid:
        status = "invalid"  # 与 verify 同口径：invalid_space_id 不装成可用
    else:
        status = "unavailable"
    return status, capability.to_dict()


# ---------------------------------------------------------------------------
# page / content / file
# ---------------------------------------------------------------------------


@page_app.command("list")
@receipt_command("page list")
@cli_errors
def page_list(directory: str = typer.Argument(..., help="Space 根目录")) -> tuple[str, dict]:
    """列出整棵页树（按 PageId 排序；`path` 是当前物理绑定）。"""

    result = _load(directory)
    model = _usable(result)
    rows = [
        _page_row(record, result.page_paths.get(record.page_id, ""))
        for record in sorted(model.pages.values(), key=lambda item: item.page_id)
    ]
    return "ok", {
        "space_id": model.space_id,
        "root_page_id": model.root_page_id,
        "count": len(rows),
        "pages": rows,
    }


@page_app.command("get")
@receipt_command("page get")
@cli_errors
def page_get(
    directory: str = typer.Argument(..., help="Space 根目录"),
    page: str = typer.Option(..., "--page", help="PageId"),
) -> tuple[str, dict]:
    """单页元信息（含物理绑定、附属文件、别名；rich 页附 block 锚点清单）。"""

    result = _load(directory)
    model = _usable(result)
    record = _page(model, page)
    payload = _page_row(record, result.page_paths.get(page, ""))
    payload["revision"] = record.revision
    if record.content_profile == PROFILE_RICH and isinstance(record.content, ast.Document):
        payload["block_ids"] = list(ast.block_ids(record.content))
    return "ok", payload


def _content_payload(root: str, result: LoadResult, record: Any, page_id: str) -> dict[str, Any]:
    """正文权威读取 + 投影降级报告（plain 派生 / rich 投影两条路）。"""

    relative = result.page_paths.get(page_id, "")
    body = layout.read_body(root, relative, record.content_profile, page_id=page_id)
    payload: dict[str, Any] = {
        "page_id": page_id,
        "content_profile": record.content_profile,
        "authority": body.authority,
        "path": relative,
        "notices": [item.to_dict() for item in body.notices],
    }
    if record.content_profile == PROFILE_PLAIN:
        converted = ast.convert_markdown(str(body.content))
        payload.update(
            content=ast.document_to_dict(converted.document),
            degradations=[item.to_dict() for item in converted.degradations],
            unresolved=list(converted.unresolved_references),
            text=str(body.content),
        )
    else:
        projected = ast.to_markdown(body.content)
        payload.update(
            content=ast.document_to_dict(body.content),
            degradations=[item.to_dict() for item in projected.degradations],
            unresolved=[],
            text=projected.text,
        )
    return payload


@content_app.command("read")
@receipt_command("content read")
@cli_errors
def content_read(
    directory: str = typer.Argument(..., help="Space 根目录"),
    page: str = typer.Option(..., "--page", help="PageId"),
) -> tuple[str, dict]:
    """正文**权威**读取（plain=__index__.md / rich=__content__.json）+ 投影降级报告。"""

    root = _root(directory)
    result = _load(root)
    model = _usable(result)
    return "ok", _content_payload(root, result, _page(model, page), page)


@file_app.command("list")
@receipt_command("file list")
@cli_errors
def file_list(
    directory: str = typer.Argument(..., help="Space 根目录"),
    page: str | None = typer.Option(None, "--page", help="PageId（文件 owner；省略=全 Space）"),
    media_type: str | None = typer.Option(
        None, "--media-type", help="按 manifest 的 media_type 过滤（支持 type/* 通配）"
    ),
    schema: str | None = typer.Option(
        None, "--schema", help="按 JSON 载体顶层 schema 过滤（lint 按类型找卡）"
    ),
) -> tuple[str, dict]:
    """列出文件（清单事实 + 当前物理路径）；可按 owner / media_type / schema 过滤。"""

    root = _root(directory)
    result = _load(root)
    model = _usable(result)
    if page is not None:
        _page(model, page)
    records = backend.list_files(
        root,
        model,
        result.file_paths,
        media_type=media_type,
        schema=schema,
        owner_page_id=page,
    )
    rows = [
        {
            "file_id": record.file_id,
            "owner_page_id": record.owner_page_id,
            "filename": record.filename,
            "media_type": record.media_type,
            "size": record.size,
            "sha256": record.sha256,
            "path": result.file_paths.get(record.file_id, ""),
            "projected": bool(getattr(record, "projected", False)),
        }
        for record in records
    ]
    payload: dict[str, Any] = {
        "count": len(rows),
        "files": rows,
        "filters": {"media_type": media_type, "schema": schema},
    }
    if page is not None:
        payload["page_id"] = page
    return "ok", payload


@file_app.command("copy-out")
@receipt_command("file copy-out")
@cli_errors
def file_copy_out(
    directory: str = typer.Argument(..., help="Space 根目录"),
    page: str = typer.Option(..., "--page", help="PageId（也接受物理相对目录，如 alpha）"),
    file: str = typer.Option(..., "--file", help="FileId（manifest 条目）"),
    out: str = typer.Option(..., help="目标文件路径"),
) -> tuple[str, dict]:
    """按 manifest 定位一份文件，把权威字节复制到目标（对象区优先，物化视图回退）。

    1.3.0：Space 单池 CAS 退役，`--digest` 不再唯一；改为 `--page` + `--file`。
    """

    root = _root(directory)
    result = _load(root)
    model = _usable(result)
    page_id = (
        page
        if page in result.page_paths
        else next((item for item, rel in result.page_paths.items() if rel == page), None)
    )
    if page_id is None:
        raise ForgeError(ErrorCode.page_not_found, f"页不存在：{page}", {"page_id": page})
    page_rel = result.page_paths[page_id]
    record = model.files.get(file)
    if record is None or record.owner_page_id != page_id:
        raise ForgeError(
            ErrorCode.file_not_found,
            f"页 {page_id} 下没有文件：{file}",
            {"page_id": page_id, "file_id": file},
        )
    entries, _ = layout.read_manifest(root, page_rel)
    entry = next((item for item in entries if item.file_id == file), None)
    if entry is None:
        raise ForgeError(
            ErrorCode.file_not_found,
            f"页 {page_id} 的 manifest 没有文件：{file}",
            {"page_id": page_id, "file_id": file},
        )
    if entry.ref is not None:
        raise ForgeError(
            "reference_only",
            f"{file} 是上游引用（reference-only），字节不属于本 Page："
            "需 --deepcopy 纳入本 Page（M3 提供），不能直接 copy-out",
            {"page_id": page_id, "file_id": file, "ref": dict(entry.ref)},
        )
    if entry.uses_objects:
        try:
            payload = objects.get(
                root,
                page_rel,
                entry.sha256,
                allow_hardlinks=_ALLOW_HARDLINKS["value"],
            )
        except fsops.PathGuardError as exc:
            code = _ADAPTER_ERROR_CODES.get(exc.code, ErrorCode.io_error)
            details = {"sha256": entry.sha256}
            if exc.code == objects.E_OBJECT_NOT_FETCHED:
                details["hint"] = "对象是未拉取的 LFS 指针：在工作区执行 git lfs pull"
            raise ForgeError(code, exc.message, details) from exc
        digest = entry.sha256
    else:
        relative = layout.space_relative_file_path(page_rel, entry.path)
        try:
            payload = fsops.read_guarded(root, relative).data
        except fsops.PathGuardError as exc:
            raise ForgeError(
                ErrorCode.bytes_unavailable, exc.message, {"path": relative}
            ) from exc
        digest = hashlib.sha256(payload).hexdigest()
    try:
        fsops.atomic_write(str(out), payload)
    except (fsops.PathGuardError, OSError) as exc:
        raise ForgeError(ErrorCode.io_error, str(exc), {"out": str(out)}) from exc
    return "committed", {
        "page_id": page_id,
        "file_id": file,
        "sha256": digest,
        "out": str(out),
        "bytes": len(payload),
    }


# ---------------------------------------------------------------------------
# verify
# ---------------------------------------------------------------------------


#: `verify.placeholders` 收录的诊断码。
_PLACEHOLDER_CODES = frozenset({"bytes_unavailable", "file_bytes_unavailable", "file_missing"})


def _verify_report(result: LoadResult, core: list[Any]) -> tuple[bool, dict[str, Any]]:
    """`verify` 的报告正文：结构 + 清单哈希 + 面包屑/占位单列（core 复算做摘要）。"""
    core_errors = [item for item in core if item.severity == "error"]
    usable = bool(result.usable and not core_errors)
    payload = {
        "space_id": result.model.space_id if result.model is not None else None,
        "usable": usable,
        "consistency": result.consistency,
        "consistency_reason": result.consistency_reason,
        "counts": {
            "pages": len(result.model.pages) if result.model is not None else 0,
            "files": len(result.model.files) if result.model is not None else 0,
            "relations": len(result.model.relations) if result.model is not None else 0,
            "aliases": len(result.model.aliases) if result.model is not None else 0,
        },
        "core": {
            "errors": len(core_errors),
            "unresolved": len([item for item in core if item.severity == "unresolved"]),
            "codes": sorted({item.code for item in core}),
        },
        "errors": [item.to_dict() for item in result.errors],
        "warnings": [item.to_dict() for item in result.violations if item.severity == "warning"],
        "unresolved": [item.to_dict() for item in result.unresolved],
        "breadcrumb": [
            item.to_dict() for item in result.notices if item.code == "post_publish_mixed_state"
        ],
        # 占位/不可读两族：`bytes_unavailable`（正文/元信息，StructureError 的 detail_code）、
        # `file_bytes_unavailable` / `file_missing`。
        # 三者都是「证据链断口」——必须与占位同列，不能藏在 errors 里被一眼扫过。
        "placeholders": [
            item.to_dict()
            for item in result.violations
            if item.code in _PLACEHOLDER_CODES
        ],
        # 1.3.0（M1-B）：完整性判定（complete/history-only/not_fetched/broken 按页汇总 +
        # 不完整明细；reference_only 单列，不计 invalid）。既有字段一个不删。
        "integrity": result.integrity,
        "notices": [item.to_dict() for item in result.notices],
    }
    return usable, payload


@app.command("verify")
@receipt_command("verify")
@cli_errors
def verify(directory: str = typer.Argument(..., help="Space 根目录")) -> tuple[str, dict]:
    """全树合法性：结构 + 清单哈希（load 已校验）+ 面包屑/占位/完整性单列报告。"""

    result = _load(directory, integrity=True)
    core = validate_space(result.model) if result.model is not None else []
    usable, payload = _verify_report(result, core)
    if usable:
        return "ok", payload
    return ("unavailable" if result.model is None else "invalid"), payload


# ---------------------------------------------------------------------------
# skill（同源：模板渲染 + 戳哈希 + 注入 / 校验）
# ---------------------------------------------------------------------------


@skill_app.command("render")
@receipt_command("skill render")
@cli_errors
def skill_render(
    out: str = typer.Option(
        "", "--out", help="把渲染产物写进 <out>/arca-wiki/（省略=只在内存渲染并报告）"
    ),
    check: bool = typer.Option(
        False, "--check", help="只校验包内已提交产物是否等于现场渲染（不一致 → render_stale）"
    ),
) -> tuple[str, dict]:
    """渲染 SKILL.md（戳 tool_version / protocol_version / commands_sha256）；--check 做构建期防漂移。"""

    if out and check:
        raise ForgeError(ErrorCode.usage_error, "--out 与 --check 不能同时给")
    if out:
        return "committed", skillpack.render_to(out, app)
    report = skillpack.render_report(app)
    if check and not report["fresh"]:
        raise ForgeError(
            ErrorCode.operation_conflict,
            "包内生成物与现场渲染不一致（render_stale）："
            "改了模板或命令面却没重新渲染；跑 aw skill render --out <pkg>/resources/skills",
            {"detail_code": "render_stale", **report},
            status="invalid",
        )
    return "ok", report


@skill_app.command("inject")
@receipt_command("skill inject")
@cli_errors
def skill_inject(
    target: str = typer.Option(
        "project",
        "--target",
        "-t",
        help="布局名 project|user，或显式目录（渲染并注入 <target>/arca-wiki/）",
    ),
    force: bool = typer.Option(False, "--force", help="目标已存在时覆盖（默认拒绝）"),
) -> Any:
    """渲染并注入本 skill，写 `.forge-skill.json` 元数据（默认拒绝覆盖，--force 覆盖）。"""

    return skillpack.inject(target, app, force=force)


@skill_app.command("verify")
@receipt_command("skill verify")
@cli_errors
def skill_verify(
    target: str = typer.Option(
        "project", "--target", "-t", help="布局名 project|user，或显式目录"
    ),
) -> Any:
    """重算 content_sha256 + 比对协议/命令面戳 + 索引结构；任一漂移即 invalid。"""

    return skillpack.verify(target, app)


def main(argv: list[str] | None = None) -> int:
    # 回执 envelope 的 tool 必须标识被调用工具：显式传本库 TOOL_ID，
    # 不得沿用 forge 封装层缺省的 study-arca-forge。
    return run_app(app, argv, prog_name="aw", tool_id=TOOL_ID)


if __name__ == "__main__":
    raise SystemExit(main())
