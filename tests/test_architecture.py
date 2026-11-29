"""架构闸门（P1.2）：core 零 I/O、零物理知识、零上游依赖。

两条铁律：

1. **依赖方向**：core ← 一切。core 不得 import forge / adapters / store / interop / cli。
2. **零 I/O**：core 不得 open()、不得 import subprocess/socket/os/io/pathlib 等触碰宿主的模块。
   `import pathlib` 仅允许出现在 `if TYPE_CHECKING:` 块内（类型注解用）。

测试遍历 `src/arca_wiki/core/` 全部 .py，既做 AST 级模块名断言（能抓到别名导入），
也做源码文本级黑名单扫描（能抓到 `open(` 这类调用）。任一违反即红。
"""

from __future__ import annotations

import ast as pyast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CORE = ROOT / "src" / "arca_wiki" / "core"

#: core 内部允许的兄弟层（一个都不该出现）
FORBIDDEN_LAYERS = {"adapters", "store", "interop", "cli", "snapshot", "schema"}

#: 禁止的第三方/本家族上游包
FORBIDDEN_TOP_LEVEL = {"arca_forge", "study_arca", "sa"}

#: 禁止的标准库模块（触碰宿主：文件系统/网络/进程/环境）
FORBIDDEN_STDLIB = {
    "subprocess",
    "socket",
    "shutil",
    "tempfile",
    "os",
    "io",
    "sqlite3",
    "http",
    "urllib",
    "requests",
    "asyncio",
    "threading",
    "multiprocessing",
    "glob",
    "platform",
}

#: 源码文本级黑名单（抓调用而不只是导入）
FORBIDDEN_TEXT = ("open(", "subprocess", "socket", "os.environ", "Path(", "pkg_resources")

#: 允许的标准库（显式白名单，新增须先想清楚是否纯函数）
ALLOWED_STDLIB = {
    "__future__",
    "dataclasses",
    "enum",
    "typing",
    "collections",
    "collections.abc",
    "hashlib",
    "re",
    "time",
    "secrets",
    "types",
    "string",
    "math",
    "itertools",
    "functools",
    "abc",
    "copy",
    "json",
    "pathlib",  # 仅在 TYPE_CHECKING 下允许（见 test_pathlib_only_under_type_checking）
}


def core_files() -> list[Path]:
    files = sorted(CORE.rglob("*.py"))
    assert files, f"未找到 core 源文件：{CORE}"
    return files


def imported_modules(tree: pyast.Module) -> list[tuple[str, pyast.AST]]:
    found: list[tuple[str, pyast.AST]] = []
    for node in pyast.walk(tree):
        if isinstance(node, pyast.Import):
            for alias in node.names:
                found.append((alias.name, node))
        elif isinstance(node, pyast.ImportFrom):
            if node.level == 0 and node.module:
                found.append((node.module, node))
    return found


def test_core_has_no_upstream_or_layer_imports():
    offenders: list[str] = []
    for path in core_files():
        tree = pyast.parse(path.read_text(encoding="utf-8"))
        for module, _node in imported_modules(tree):
            top = module.split(".")[0]
            if top in FORBIDDEN_TOP_LEVEL:
                offenders.append(f"{path.name}: {module}")
            if top == "arca_wiki":
                parts = module.split(".")
                if len(parts) > 1 and parts[1] in FORBIDDEN_LAYERS:
                    offenders.append(f"{path.name}: {module}")
    assert not offenders, f"core 横向/上行依赖：{offenders}"


def test_core_imports_only_stdlib_whitelist_and_siblings():
    offenders: list[str] = []
    for path in core_files():
        tree = pyast.parse(path.read_text(encoding="utf-8"))
        for module, _node in imported_modules(tree):
            top = module.split(".")[0]
            if top == "arca_wiki":
                continue
            if module in ALLOWED_STDLIB or top in ALLOWED_STDLIB:
                continue
            offenders.append(f"{path.name}: {module}")
    assert not offenders, f"core 出现未登记依赖（先确认是否纯函数再登记白名单）：{offenders}"


def test_core_has_no_host_touching_stdlib():
    offenders: list[str] = []
    for path in core_files():
        tree = pyast.parse(path.read_text(encoding="utf-8"))
        for module, _node in imported_modules(tree):
            top = module.split(".")[0]
            if top in FORBIDDEN_STDLIB:
                offenders.append(f"{path.name}: {module}")
    assert not offenders, f"core 触碰宿主：{offenders}"


def test_core_source_text_has_no_io_calls():
    offenders: list[str] = []
    for path in core_files():
        source = path.read_text(encoding="utf-8")
        for needle in FORBIDDEN_TEXT:
            if needle in source:
                offenders.append(f"{path.name}: {needle}")
    assert not offenders, f"core 源码含 I/O 痕迹：{offenders}"


def test_pathlib_only_under_type_checking():
    """`import pathlib` 允许，但只能出现在 `if TYPE_CHECKING:` 块内。"""

    offenders: list[str] = []
    for path in core_files():
        tree = pyast.parse(path.read_text(encoding="utf-8"))
        guarded: set[int] = set()
        for node in pyast.walk(tree):
            if isinstance(node, pyast.If):
                test = pyast.dump(node.test)
                if "TYPE_CHECKING" in test:
                    for child in pyast.walk(node):
                        guarded.add(id(child))
        for module, node in imported_modules(tree):
            if module.split(".")[0] == "pathlib" and id(node) not in guarded:
                offenders.append(f"{path.name}: {module}")
    assert not offenders, f"pathlib 只能用于 TYPE_CHECKING 注解：{offenders}"


def test_architecture_gate_is_effective():
    """闸门自检：把违禁写法塞进内存源码，扫描逻辑必须能判红。"""

    sample = pyast.parse("from arca_forge.protocol import ErrorCode\nimport pathlib\n")
    modules = [module for module, _node in imported_modules(sample)]
    assert "arca_forge.protocol" in modules
    assert "pathlib" in modules
    assert "from arca_forge.protocol import ErrorCode" in pyast.unparse(sample)
