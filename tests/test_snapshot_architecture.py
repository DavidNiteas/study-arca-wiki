"""架构闸门（P1.5）：snapshot 层的依赖方向与哈希入口唯一性。

铁律：

1. **层级**：`core ← snapshot`。snapshot 只准 import `arca_wiki.core.*` 与纯 stdlib/`rfc8785`；
   core 的闸门（`test_architecture.py` 的 `FORBIDDEN_LAYERS` 已含 `snapshot`）反向也钉死了。
2. **store / adapters 不得 import snapshot**：账本只吃**形状**（P14-3 的 dict），不吃模块。
   否则「store 之上还有 snapshot」和「snapshot 之上还有 store」会同时成立，依赖图变成环。
3. **哈希入口唯一**：`hashlib.sha256` 只准出现在 `canonical.py`（P14-9 的教训：
   `json.dumps` + `sha256` 散落即静默漂移）。
4. **不触碰宿主**：snapshot 是纯语义层，不 open 文件、不开 socket、不 import adapters。
"""

from __future__ import annotations

import ast as pyast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "arca_wiki"
SNAPSHOT = SRC / "snapshot"

ALLOWED_TOP_LEVEL = {"arca_wiki", "rfc8785"}
ALLOWED_STDLIB = {
    "__future__",
    "copy",
    "dataclasses",
    "datetime",
    "hashlib",
    "json",
    "typing",
    "collections",
    "collections.abc",
    "abc",
    "enum",
    "re",
    "math",
}
FORBIDDEN_SIBLINGS = {"adapters", "store", "cli", "interop", "schema"}

TEXT_BLACKLIST: tuple[tuple[str, str], ...] = (
    ("open(", r"(?<![\w.])open\("),
    ("eval(", r"(?<![\w.])eval\("),
    ("exec(", r"(?<![\w.])exec\("),
    ("compile(", r"(?<![\w.])compile\("),
    ("__import__", r"\b__import__\b"),
    ("importlib", r"\bimportlib\b"),
)


def snapshot_files() -> list[Path]:
    files = sorted(SNAPSHOT.rglob("*.py"))
    assert files, f"未找到 snapshot 源文件：{SNAPSHOT}"
    return files


def package_of(filename: str) -> str:
    parts = [part for part in filename.replace("\\", "/").split("/") if part]
    for position, part in enumerate(parts):
        if part == "arca_wiki":
            return ".".join(parts[position:-1])
    return ""


def absolute_modules(filename: str, source: str) -> list[str]:
    tree = pyast.parse(source)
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


def test_snapshot_modules_exist():
    names = {path.name for path in snapshot_files()}
    assert {"__init__.py", "canonical.py", "document.py", "diff.py", "errors.py"} <= names


def test_snapshot_imports_only_core_and_pure_stdlib():
    offenders: list[str] = []
    for path in snapshot_files():
        relative = path.relative_to(ROOT).as_posix()
        for module in absolute_modules(relative, path.read_text(encoding="utf-8")):
            top = module.split(".")[0]
            if top == "arca_wiki":
                parts = set(module.split(".")[1:])
                if parts & FORBIDDEN_SIBLINGS:
                    offenders.append(f"{relative}: {module}")
                continue
            if module in ALLOWED_STDLIB or top in ALLOWED_STDLIB or top in ALLOWED_TOP_LEVEL:
                continue
            offenders.append(f"{relative}: {module}")
    assert offenders == [], offenders


def test_snapshot_does_not_import_store_or_adapters():
    offenders = [
        module
        for path in snapshot_files()
        for module in absolute_modules(path.as_posix(), path.read_text(encoding="utf-8"))
        if module.split(".")[0] == "arca_wiki" and set(module.split(".")[1:]) & {"store", "adapters"}
    ]
    assert offenders == []


def test_core_store_and_adapters_never_import_snapshot():
    """反向钉死：底层不得认识 snapshot（依赖方向单向）。"""

    offenders: list[str] = []
    for layer in ("core", "store", "adapters"):
        for path in sorted((SRC / layer).rglob("*.py")):
            source = path.read_text(encoding="utf-8")
            for module in absolute_modules(path.as_posix(), source):
                if module.split(".")[0] == "arca_wiki" and "snapshot" in module.split(".")[1:]:
                    offenders.append(f"{path.name}: {module}")
    assert offenders == []


def test_snapshot_has_no_host_touching_calls():
    offenders: list[str] = []
    for path in snapshot_files():
        source = path.read_text(encoding="utf-8")
        for label, pattern in TEXT_BLACKLIST:
            if re.search(pattern, source):
                offenders.append(f"{path.name}: {label}")
    assert offenders == []


def test_hashing_lives_only_in_canonical():
    users = [
        path.name
        for path in snapshot_files()
        if "hashlib" in path.read_text(encoding="utf-8")
    ]
    assert users == ["canonical.py"], users


def test_no_reverse_import_from_gc_or_ledger():
    """GC/账本不得为了「方便」import snapshot 的 canonical（否则 store 依赖 snapshot）。"""

    offenders: list[str] = []
    for name in ("gc.py", "ledger.py", "fs_impl.py", "cas.py"):
        path = SRC / "store" / name
        for module in absolute_modules(path.as_posix(), path.read_text(encoding="utf-8")):
            if module.split(".")[0] == "arca_wiki" and "snapshot" in module.split("."):
                offenders.append(f"{name}: {module}")
    assert offenders == []
