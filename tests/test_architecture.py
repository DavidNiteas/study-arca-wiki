"""架构闸门（P1.2）：core 零 I/O、零物理知识、零上游依赖。

两条铁律：

1. **依赖方向**：core ← 一切。core 不得 import forge / adapters / store / interop / cli。
2. **零 I/O**：core 不得 open()、不得 import subprocess/socket/os/io/pathlib 等触碰宿主的模块。
   `import pathlib` 仅允许出现在 `if TYPE_CHECKING:` 块内（类型注解用）。

扫描分五条规则（每条都能单独喂合成源码做反转注入）：

| 规则 | 函数 | 抓什么 |
|---|---|---|
| 层级/上行依赖 | `layer_offenders` | `arca_forge`、`arca_wiki.<层>`，**含相对导入解析后的绝对名** |
| 依赖白名单 | `dependency_offenders` | 未登记的第三方/stdlib 模块 |
| 宿主触碰 | `host_offenders` | os/io/subprocess/socket/urllib… |
| 文本黑名单 | `text_offenders` | `open(`、`eval(`、`exec(`、`compile(`、`__import__`、`importlib` |
| pathlib 守卫 | `pathlib_offenders` | 未被**紧邻** `if TYPE_CHECKING:` 包裹的 pathlib 导入 |

终修轮 C6 修了两处漏网：相对导入（`from ..store import x`）此前被 `node.level == 0` 过滤
直接丢弃；`if not TYPE_CHECKING:` 此前被当成守卫放行。
"""

from __future__ import annotations

import ast as pyast
import re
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
    "importlib",
}

#: 源码文本级黑名单：`(标签, 正则)`。正则用于避免把 `re.compile(` / `model.eval(` 误判成
#: 动态执行（`(?<![\w.])` = 前面不是标识符字符或点号，即裸内置调用）。
FORBIDDEN_TEXT: tuple[tuple[str, str], ...] = (
    ("open(", r"(?<![\w.])open\("),
    ("subprocess", r"\bsubprocess\b"),
    ("socket", r"\bsocket\b"),
    ("os.environ", r"\bos\.environ\b"),
    ("Path(", r"(?<![\w.])Path\("),
    ("pkg_resources", r"\bpkg_resources\b"),
    ("eval(", r"(?<![\w.])eval\("),
    ("exec(", r"(?<![\w.])exec\("),
    ("compile(", r"(?<![\w.])compile\("),
    ("__import__", r"\b__import__\b"),
    ("importlib", r"\bimportlib\b"),
)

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
    "pathlib",  # 仅在 TYPE_CHECKING 下允许（见 pathlib_offenders）
}


# ---------------------------------------------------------------------------
# 扫描原语（可对合成源码单独调用 → 反转注入测试）
# ---------------------------------------------------------------------------


def core_files() -> list[Path]:
    files = sorted(CORE.rglob("*.py"))
    assert files, f"未找到 core 源文件：{CORE}"
    return files


def package_of(filename: str) -> str:
    """源码文件所属包（如 `src/arca_wiki/core/identity/ids.py` → `arca_wiki.core.identity`）。"""

    parts = [part for part in filename.replace("\\", "/").split("/") if part]
    for position, part in enumerate(parts):
        if part == "arca_wiki":
            return ".".join(parts[position:-1])
    return ""


def absolute_modules(tree: pyast.Module, filename: str) -> list[str]:
    """导入语句 → 绝对模块名（相对导入按文件所在包解析，终修轮 C6）。"""

    package = package_of(filename)
    result: list[str] = []
    for node in pyast.walk(tree):
        if isinstance(node, pyast.Import):
            result.extend(alias.name for alias in node.names)
            continue
        if not isinstance(node, pyast.ImportFrom):
            continue
        if not node.level:
            if node.module:
                result.append(node.module)
            continue
        scope = package.split(".") if package else []
        trim = node.level - 1
        if trim:
            scope = scope[:-trim] if trim <= len(scope) else []
        base = ".".join(part for part in scope if part)
        if node.module:
            result.append(f"{base}.{node.module}" if base else node.module)
        elif base:
            result.append(base)
    return result


def layer_offenders(filename: str, source: str) -> list[str]:
    """层级/上行依赖违例（含相对导入解析后的绝对名）。"""

    offenders: list[str] = []
    for module in absolute_modules(pyast.parse(source), filename):
        top = module.split(".")[0]
        if top in FORBIDDEN_TOP_LEVEL:
            offenders.append(f"{filename}: {module}")
        if top == "arca_wiki" and set(module.split(".")[1:]) & FORBIDDEN_LAYERS:
            offenders.append(f"{filename}: {module}")
    return offenders


def dependency_offenders(filename: str, source: str) -> list[str]:
    """未登记依赖（白名单之外）。"""

    offenders: list[str] = []
    for module in absolute_modules(pyast.parse(source), filename):
        top = module.split(".")[0]
        if top == "arca_wiki":
            continue
        if module in ALLOWED_STDLIB or top in ALLOWED_STDLIB:
            continue
        offenders.append(f"{filename}: {module}")
    return offenders


def host_offenders(filename: str, source: str) -> list[str]:
    """触碰宿主的 stdlib 模块。"""

    offenders: list[str] = []
    for module in absolute_modules(pyast.parse(source), filename):
        if module.split(".")[0] in FORBIDDEN_STDLIB:
            offenders.append(f"{filename}: {module}")
    return offenders


def text_offenders(filename: str, source: str) -> list[str]:
    """源码文本里的 I/O 与动态执行痕迹。"""

    offenders: list[str] = []
    for label, pattern in FORBIDDEN_TEXT:
        if re.search(pattern, source):
            offenders.append(f"{filename}: {label}")
    return offenders


def is_type_checking_guard(test: pyast.expr) -> bool:
    """只认紧邻的 `if TYPE_CHECKING:`——`if not TYPE_CHECKING:` 不算守卫（终修轮 C6）。"""

    return isinstance(test, pyast.Name) and test.id == "TYPE_CHECKING"


def type_checking_guard_ids(tree: pyast.Module) -> set[int]:
    guarded: set[int] = set()
    for node in pyast.walk(tree):
        if isinstance(node, pyast.If) and is_type_checking_guard(node.test):
            for child in pyast.walk(node):
                guarded.add(id(child))
    return guarded


def pathlib_offenders(filename: str, source: str) -> list[str]:
    """未被 TYPE_CHECKING 守卫的 pathlib 导入。"""

    tree = pyast.parse(source)
    guarded = type_checking_guard_ids(tree)
    offenders: list[str] = []
    for node in pyast.walk(tree):
        names: list[str] = []
        if isinstance(node, pyast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, pyast.ImportFrom) and not node.level and node.module:
            names = [node.module]
        for name in names:
            if name.split(".")[0] == "pathlib" and id(node) not in guarded:
                offenders.append(f"{filename}: {name}")
    return offenders


# ---------------------------------------------------------------------------
# 真仓扫描
# ---------------------------------------------------------------------------


def _scan_all(rule) -> list[str]:
    offenders: list[str] = []
    for path in core_files():
        relative = path.relative_to(ROOT).as_posix()
        offenders.extend(rule(relative, path.read_text(encoding="utf-8")))
    return offenders


def test_core_has_no_upstream_or_layer_imports():
    offenders = _scan_all(layer_offenders)
    assert not offenders, f"core 横向/上行依赖：{offenders}"


def test_core_imports_only_stdlib_whitelist_and_siblings():
    offenders = _scan_all(dependency_offenders)
    assert not offenders, f"core 出现未登记依赖（先确认是否纯函数再登记白名单）：{offenders}"


def test_core_has_no_host_touching_stdlib():
    offenders = _scan_all(host_offenders)
    assert not offenders, f"core 触碰宿主：{offenders}"


def test_core_source_text_has_no_io_calls():
    offenders = _scan_all(text_offenders)
    assert not offenders, f"core 源码含 I/O 或动态执行痕迹：{offenders}"


def test_pathlib_only_under_type_checking():
    offenders = _scan_all(pathlib_offenders)
    assert not offenders, f"pathlib 只能用于 TYPE_CHECKING 注解：{offenders}"


# ---------------------------------------------------------------------------
# 反转注入（终修轮 C6）：合成源码必须被判红
# ---------------------------------------------------------------------------

IDENTITY_FILE = "src/arca_wiki/core/identity/ids.py"


def test_gate_resolves_relative_imports_to_absolute_layers():
    source = "from ..store import put_blob\n"
    assert "arca_wiki.core.store" in absolute_modules(pyast.parse(source), IDENTITY_FILE)
    assert layer_offenders(IDENTITY_FILE, source), "相对导入 store 必须被层级禁令抓到"

    deeper = "from ...store import put_blob\n"
    assert "arca_wiki.store" in absolute_modules(pyast.parse(deeper), IDENTITY_FILE)
    assert layer_offenders(IDENTITY_FILE, deeper)


def test_gate_does_not_treat_not_type_checking_as_guard():
    inverted = "if not TYPE_CHECKING:\n    import pathlib\n"
    assert layer_offenders(IDENTITY_FILE, inverted) == []
    assert pathlib_offenders(IDENTITY_FILE, inverted), "`if not TYPE_CHECKING:` 不是守卫"

    proper = "if TYPE_CHECKING:\n    import pathlib\n"
    assert pathlib_offenders(IDENTITY_FILE, proper) == []


def test_gate_detects_dynamic_execution():
    for snippet in (
        "v = eval('1')\n",
        "exec('x')\n",
        "compile('x', 'y', 'exec')\n",
        "__import__('os')\n",
        "import importlib\n",
    ):
        assert text_offenders(IDENTITY_FILE, snippet), snippet
    assert text_offenders(IDENTITY_FILE, "value = 1 + 1\n") == []


def test_gate_accepts_legal_source():
    """反向对照：合法的纯函数源码必须全部通过，闸门不能只会红。"""

    legal = (
        "from __future__ import annotations\n"
        "\n"
        "import re\n"
        "from dataclasses import dataclass\n"
        "from typing import TYPE_CHECKING\n"
        "from ..errors import Violation\n"
        "\n"
        "if TYPE_CHECKING:\n"
        "    import pathlib\n"
    )
    assert layer_offenders(IDENTITY_FILE, legal) == []
    assert dependency_offenders(IDENTITY_FILE, legal) == []
    assert host_offenders(IDENTITY_FILE, legal) == []
    assert pathlib_offenders(IDENTITY_FILE, legal) == []
    assert text_offenders(IDENTITY_FILE, legal) == []
