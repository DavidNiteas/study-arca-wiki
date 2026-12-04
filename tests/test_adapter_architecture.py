"""adapters 层的轻量边界测试（core 的架构闸门不适用于 adapters，但方向仍要守）。

铁律（本批施工约束）：

- `adapters/filesystem` **只依赖 core + stdlib**：可以 import os / pathlib / json / hashlib
  （这层的职责就是 I/O），但**不得** import `store`（P1.4 链基座）、`interop`（飞书旁挂）、
  `arca_forge`（协议回执封在 cli.py 层）。
- 反向也不能有：core 不 import adapters（已由 `test_architecture.py` 守，这里做一次交叉确认）。
- 适配器不产出协议回执：envelope 的构造只归 cli 层。

扫描手法与 core 闸门一致：解析 AST + 相对导入按包还原成绝对名（`from ..store import x`
从 `adapters/filesystem/*.py` 出发会还原成 `arca_wiki.store`）。
"""

from __future__ import annotations

import ast as pyast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ADAPTERS = ROOT / "src" / "arca_wiki" / "adapters"
CORE = ROOT / "src" / "arca_wiki" / "core"

#: adapters 不许碰的兄弟层与上游包
FORBIDDEN_LAYERS = {"store", "interop", "snapshot", "schema", "cli"}
FORBIDDEN_TOP_LEVEL = {"arca_forge", "study_arca", "sa"}

#: 允许的第三方（一个都没有：adapters 只依赖 core + stdlib）
ALLOWED_THIRD_PARTY: frozenset[str] = frozenset()

#: stdlib 白名单（adapters 是 I/O 层，所以这里允许宿主触碰类模块）
ALLOWED_STDLIB = {
    "__future__",
    "os",
    "os.path",
    "pathlib",
    "posixpath",
    "json",
    "hashlib",
    "errno",
    "stat",
    "secrets",
    "shutil",
    "re",
    "unicodedata",
    "dataclasses",
    "typing",
    "collections",
    "collections.abc",
    "types",
    "enum",
    "itertools",
    "functools",
    "abc",
    "copy",
    "time",
    "datetime",  # P7.2：校验目录缓存要记 UTC 时间戳（verified_at / hash-at）
    "math",
    "string",
    "sqlite3",
}


def adapter_files() -> list[Path]:
    files = sorted(ADAPTERS.rglob("*.py"))
    assert files, f"未找到 adapters 源文件：{ADAPTERS}"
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
        if top == "arca_wiki" and set(module.split(".")[1:]) & FORBIDDEN_LAYERS:
            offenders.append(f"{filename}: {module}")
    return offenders


def dependency_offenders(filename: str, source: str) -> list[str]:
    offenders: list[str] = []
    for module in absolute_modules(pyast.parse(source), filename):
        top = module.split(".")[0]
        if top == "arca_wiki":
            continue
        if module in ALLOWED_STDLIB or top in ALLOWED_STDLIB:
            continue
        if top in ALLOWED_THIRD_PARTY:
            continue
        offenders.append(f"{filename}: {module}")
    return offenders


def _scan(rule) -> list[str]:
    offenders: list[str] = []
    for path in adapter_files():
        relative = path.relative_to(ROOT).as_posix()
        offenders.extend(rule(relative, path.read_text(encoding="utf-8")))
    return offenders


# ---------------------------------------------------------------------------
# 真仓扫描
# ---------------------------------------------------------------------------


def test_adapters_do_not_import_store_interop_or_forge():
    offenders = _scan(layer_offenders)
    assert not offenders, f"adapters 越过边界：{offenders}"


def test_adapters_import_only_core_and_listed_stdlib():
    offenders = _scan(dependency_offenders)
    assert not offenders, f"adapters 出现未登记依赖：{offenders}"


def test_adapters_do_not_build_protocol_receipts():
    for path in adapter_files():
        source = path.read_text(encoding="utf-8")
        assert "forge.cli-receipt" not in source
        assert "run_app" not in source
        assert "typer" not in source


def test_core_does_not_import_adapters():
    for path in sorted(CORE.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        tree = pyast.parse(source)
        for module in absolute_modules(tree, str(path)):
            assert not module.startswith("arca_wiki.adapters"), f"{path} 反向依赖了 {module}"


def test_adapter_files_exist():
    names = {path.name for path in ADAPTERS.rglob("*.py")}
    assert {"layout.py", "backend.py", "consistency.py", "errors.py"} <= names
    # P1.4：路径防护提升为共享内核 `arca_wiki/fsops.py`（adapters 与 store 共用），
    # adapters 里不再保留 paths.py 副本。
    assert (ROOT / "src" / "arca_wiki" / "fsops.py").is_file()
    assert not (ADAPTERS / "filesystem" / "paths.py").exists()


# ---------------------------------------------------------------------------
# 反转注入（闸门不能只会绿）
# ---------------------------------------------------------------------------


FILE = "src/arca_wiki/adapters/filesystem/backend.py"


def test_gate_rejects_store_import_via_relative_form():
    source = "from ...store import put_blob\n"
    assert "arca_wiki.store" in absolute_modules(pyast.parse(source), FILE)
    assert layer_offenders(FILE, source)


def test_gate_rejects_forge_receipts():
    assert layer_offenders(FILE, "from arca_forge.protocol import RECEIPT_SCHEMA\n")


def test_gate_rejects_interop_later_batch():
    assert layer_offenders(FILE, "from ...interop import feishu\n")


def test_gate_rejects_unlisted_dependency():
    assert dependency_offenders(FILE, "import requests\n")


def test_gate_accepts_legal_adapter_source():
    legal = (
        "from __future__ import annotations\n"
        "import os\n"
        "import json\n"
        "import posixpath\n"
        "from ... import fsops\n"
        "from ...core.errors import Violation\n"
        "from . import layout\n"
    )
    assert layer_offenders(FILE, legal) == []
    assert dependency_offenders(FILE, legal) == []
