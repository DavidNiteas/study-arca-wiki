"""store 层架构闸门（P1.4）：依赖方向 + 显式版本法 + 根枚举的单一归处。

铁律（本批施工约束，违反=返工）：

| # | 规则 | 抓法 |
|---|---|---|
| 1 | `store` 不 import `adapters` / `interop` / `snapshot` / `cli` / `schema` | AST（相对导入还原成绝对名） |
| 2 | `store` 不 import `arca_forge` / `study_arca` / `sa` | AST |
| 3 | `store` 依赖白名单（stdlib + `arca_wiki.core` + `arca_wiki.fsops`） | AST |
| 4 | `fsops` 是共享内核：不 import `adapters`/`store`/`cli`/`interop` | AST |
| 5 | 反向：`adapters` 不 import `store`（store 也不能反向依赖） | 文本扫描 |
| 6 | 反向：`core` 不 import `fsops`/`store`（core 仍是零 I/O） | AST |
| 7 | **显式版本法**：store 源码不得出现定时器/后台调度/休眠 | 文本黑名单 |
| 8 | `gc.py` 是四类根的唯一归处（`GC_ROOT_KINDS` + `gc_roots`） | 结构断言 |

第 4 条就是 P1.4 把 `paths.py` 提升为 `arca_wiki/fsops.py` 的理由：若把防护留在
`adapters/filesystem/` 里，store 要么 import adapters（违反 1），要么复制一份（漂移）。
"""

from __future__ import annotations

import ast as pyast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STORE = ROOT / "src" / "arca_wiki" / "store"
CORE = ROOT / "src" / "arca_wiki" / "core"
ADAPTERS = ROOT / "src" / "arca_wiki" / "adapters"
FSOPS = ROOT / "src" / "arca_wiki" / "fsops.py"

FORBIDDEN_LAYERS = {"adapters", "interop", "snapshot", "cli", "schema"}
FORBIDDEN_TOP_LEVEL = {"arca_forge", "study_arca", "sa"}

ALLOWED_STDLIB = {
    "__future__",
    "abc",
    "collections",
    "collections.abc",
    "copy",
    "dataclasses",
    "datetime",
    "enum",
    "errno",
    "functools",
    "hashlib",
    "io",
    "itertools",
    "json",
    "math",
    "os",
    "os.path",
    "pathlib",
    "posixpath",
    "re",
    "secrets",
    "shutil",
    "stat",
    "string",
    "time",
    "types",
    "typing",
    "unicodedata",
    "sqlite3",
}

#: 显式版本法：store 里出现这些痕迹 = 有人加了自动触发
SCHEDULING_BLACKLIST = (
    "threading",
    "asyncio",
    "atexit",
    "sched.",
    "Timer(",
    "time.sleep",
    "schedule(",
    "BackgroundScheduler",
)


def store_files() -> list[Path]:
    files = sorted(STORE.rglob("*.py"))
    assert files, f"未找到 store 源文件：{STORE}"
    return files


def package_of(filename: str) -> str:
    parts = [part for part in filename.replace("\\", "/").split("/") if part]
    for position, part in enumerate(parts):
        if part == "arca_wiki":
            return ".".join(parts[position:-1])
    return ""


def absolute_modules(tree: pyast.Module, filename: str) -> list[str]:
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
    offenders: list[str] = []
    for module in absolute_modules(pyast.parse(source), filename):
        top = module.split(".")[0]
        if top in FORBIDDEN_TOP_LEVEL:
            offenders.append(f"{filename}: {module}")
            continue
        if top == "arca_wiki" and set(module.split(".")[1:]) & FORBIDDEN_LAYERS:
            offenders.append(f"{filename}: {module}")
            continue
        # 相对导入「过深」（`from ...x` 已经越过 arca_wiki 包）也会解析成裸兄弟层名
        if top in FORBIDDEN_LAYERS:
            offenders.append(f"{filename}: {module}")
    return offenders


def dependency_offenders(filename: str, source: str) -> list[str]:
    offenders: list[str] = []
    for module in absolute_modules(pyast.parse(source), filename):
        top = module.split(".")[0]
        if top == "arca_wiki":
            if module == "arca_wiki":
                continue  # `from .. import fsops`：拿包再取子模块，等价于 arca_wiki.fsops
            if module not in ("arca_wiki.core", "arca_wiki.fsops", "arca_wiki.sqlite_schema") and not module.startswith(
                ("arca_wiki.core.", "arca_wiki.store")
            ):
                offenders.append(f"{filename}: {module}")
            continue
        if module in ALLOWED_STDLIB or top in ALLOWED_STDLIB:
            continue
        offenders.append(f"{filename}: {module}")
    return offenders


def scheduling_offenders(filename: str, source: str) -> list[str]:
    return [f"{filename}: {token}" for token in SCHEDULING_BLACKLIST if token in source]


def _scan_store(rule) -> list[str]:
    offenders: list[str] = []
    for path in store_files():
        relative = path.relative_to(ROOT).as_posix()
        offenders.extend(rule(relative, path.read_text(encoding="utf-8")))
    return offenders


# ---------------------------------------------------------------------------
# 真仓扫描
# ---------------------------------------------------------------------------


def test_store_does_not_import_upper_layers_or_siblings():
    offenders = _scan_store(layer_offenders)
    assert not offenders, f"store 越过边界：{offenders}"


def test_store_imports_only_whitelisted_dependencies():
    offenders = _scan_store(dependency_offenders)
    assert not offenders, f"store 出现未登记依赖：{offenders}"


def test_store_has_no_automatic_triggers():
    offenders = _scan_store(scheduling_offenders)
    assert not offenders, f"显式版本法被破坏（store 不得自动触发任何原语）：{offenders}"


def test_fsops_is_below_both_adapters_and_store():
    source = FSOPS.read_text(encoding="utf-8")
    for module in absolute_modules(pyast.parse(source), str(FSOPS)):
        top = module.split(".")[0]
        assert top not in FORBIDDEN_TOP_LEVEL, module
        if top == "arca_wiki":
            layers = set(module.split(".")[1:])
            assert not (layers & {"adapters", "store", "cli", "interop", "snapshot"}), module


def test_adapters_do_not_import_store():
    for path in sorted(ADAPTERS.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        for module in absolute_modules(pyast.parse(source), str(path)):
            assert not module.startswith("arca_wiki.store"), f"{path} 反向依赖 {module}"


def test_core_does_not_import_fsops_or_store():
    for path in sorted(CORE.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        for module in absolute_modules(pyast.parse(source), str(path)):
            assert module not in ("arca_wiki.fsops",), f"{path} 触碰宿主内核"
            assert not module.startswith("arca_wiki.store"), f"{path} 反向依赖 {module}"


def test_gc_module_owns_root_enumeration():
    source = (STORE / "gc.py").read_text(encoding="utf-8")
    assert "GC_ROOT_KINDS" in source
    assert "def gc_roots(" in source
    assert source.count("def gc_roots(") == 1
    # 四类根的常量各出现一次定义
    for kind in ("ledger_active", "pin_snapshot", "pin_object", "compress_terminal"):
        assert f'"{kind}"' in source


def test_only_gc_module_expands_recovery_payload_digests():
    """D-6：`recovery_payload.digests()` 的唯一消费者是 gc.py（根集合不许有第二个算账处）。"""

    offenders = []
    for path in store_files():
        if path.name == "gc.py":
            continue
        source = path.read_text(encoding="utf-8")
        for line_number, line in enumerate(source.splitlines(), 1):
            if ".digests()" in line and not line.strip().startswith("#"):
                offenders.append(f"{path.name}:{line_number}: {line.strip()}")
    assert not offenders, f"gc.py 之外出现根集合展开：{offenders}"


def test_store_modules_exist():
    names = {path.name for path in STORE.glob("*.py")}
    assert {"cas.py", "ledger.py", "pins.py", "gc.py", "fs_impl.py", "__init__.py"} <= names


# ---------------------------------------------------------------------------
# 反转注入（闸门不能只会绿）
# ---------------------------------------------------------------------------

LEDGER_FILE = "src/arca_wiki/store/ledger.py"


def test_gate_rejects_adapters_import_via_relative_form():
    source = "from ..adapters.filesystem import backend\n"
    assert layer_offenders(LEDGER_FILE, source)
    source_direct = "from arca_wiki.adapters import filesystem\n"
    assert layer_offenders(LEDGER_FILE, source_direct)
    # 过深的相对导入（越过 arca_wiki 包）同样必须被判红
    over_deep = "from ...adapters.filesystem import backend\n"
    assert layer_offenders(LEDGER_FILE, over_deep)


def test_gate_rejects_forge_and_snapshot():
    assert layer_offenders(LEDGER_FILE, "from arca_forge.protocol import RECEIPT_SCHEMA\n")
    assert layer_offenders(LEDGER_FILE, "from ..snapshot import canonical\n")


def test_gate_rejects_unlisted_dependency():
    assert dependency_offenders(LEDGER_FILE, "import requests\n")
    assert dependency_offenders(LEDGER_FILE, "from ...interop import feishu\n")


def test_gate_rejects_scheduling_tokens():
    assert scheduling_offenders(LEDGER_FILE, "import threading\n")
    assert scheduling_offenders(LEDGER_FILE, "time.sleep(1)\n")
    assert scheduling_offenders(LEDGER_FILE, "timer = Timer(5, gc)\n")


def test_gate_accepts_legal_store_source():
    legal = (
        "from __future__ import annotations\n"
        "\n"
        "import hashlib\n"
        "import json\n"
        "import os\n"
        "from dataclasses import dataclass\n"
        "from typing import Any\n"
        "\n"
        "from ... import fsops\n"
        "from ..core.errors import Violation\n"
        "from .cas import CasStore, digest_of\n"
    )
    assert layer_offenders(LEDGER_FILE, legal) == []
    assert dependency_offenders(LEDGER_FILE, legal) == []
    assert scheduling_offenders(LEDGER_FILE, legal) == []
