"""`arca_wiki.snapshot`：语义投影 + JCS 规范化 + 快照文档 + 三维对账（P1.5）。

对外只有四个入口：

```python
from arca_wiki.snapshot import snapshot_document, snapshot_semantics, diff, project_semantics
```

- `canonical`：契约 §3 的唯一哈希入口（RFC 8785 生产实现 + 手写预言机互验）；
- `document`：`wiki-snapshot/v2` 语义投影 + `arca-wiki/snapshot/v1` 信封 + 语义还原；
- `diff`：`wiki-diff/v1` 三维对账（书架 / 内容与文件 / 承诺元信息）。

依赖方向：`core ← snapshot`（snapshot 不 import adapters/store/cli——账本只吃形状，
不吃模块；见 `tests/test_snapshot_architecture.py`）。
"""

from __future__ import annotations

from .canonical import (
    DEPTH_LIMIT,
    SAFE_MAX,
    SAFE_MIN,
    TREE_KEYS,
    CanonicalError,  # noqa: F401  （从 errors 再导出，调用方不必记两个模块）
    assert_canonical_agreement,
    canonical_json,
    canonical_json_reference,
    file_hash,
    loads_checked,
    page_hash,
    semantic_bytes,
    semantic_hash,
    sha256_hex,
    tree_hash,
)
from .diff import (
    DIFF_SCHEMA,
    DIFFERENT,
    DIMENSIONS,
    EQUAL,
    UNPROVEN,
    DiffResult,
    diff,
)
from .document import (
    CONSISTENCY_ATOMIC,
    CONSISTENCY_KINDS,
    CONSISTENCY_MIXED,
    CONSISTENCY_OBSERVED,
    DEFAULT_TRIGGER,
    SEMANTICS_SCHEMA,
    SCOPE_FULL,
    SNAPSHOT_SCHEMA,
    SPEC_VERSION,
    SnapshotDocument,
    SnapshotError,
    model_from_semantics,
    normalize_scope,
    objects_of,
    project_semantics,
    scope_page_id,
    semantic_hash_of,
    snapshot_document,
    snapshot_semantics,
    subtree_model,
    subtree_scope,
)

__all__ = [
    "CONSISTENCY_ATOMIC",
    "CONSISTENCY_KINDS",
    "CONSISTENCY_MIXED",
    "CONSISTENCY_OBSERVED",
    "DEFAULT_TRIGGER",
    "DEPTH_LIMIT",
    "DIFF_SCHEMA",
    "DIFFERENT",
    "DIMENSIONS",
    "EQUAL",
    "SAFE_MAX",
    "SAFE_MIN",
    "SCOPE_FULL",
    "SEMANTICS_SCHEMA",
    "SNAPSHOT_SCHEMA",
    "SPEC_VERSION",
    "TREE_KEYS",
    "UNPROVEN",
    "CanonicalError",
    "DiffResult",
    "SnapshotDocument",
    "SnapshotError",
    "assert_canonical_agreement",
    "canonical_json",
    "canonical_json_reference",
    "diff",
    "file_hash",
    "loads_checked",
    "model_from_semantics",
    "normalize_scope",
    "objects_of",
    "page_hash",
    "project_semantics",
    "scope_page_id",
    "semantic_bytes",
    "semantic_hash",
    "semantic_hash_of",
    "sha256_hex",
    "snapshot_document",
    "snapshot_semantics",
    "subtree_model",
    "subtree_scope",
    "tree_hash",
]
