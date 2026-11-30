"""SQLite DDL 的适配器侧入口（实现位于共享内核 `arca_wiki.sqlite_schema`）。

适配器与 store 都要看到同一份表形状，而两者互不 import；DDL 因此放在包根。
本文件只是把同一批符号再导出一次，让 `adapters/sqlite` 的读码入口自洽：

```python
from .schema import MAX_BLOB_BYTES, connect
```
"""

from __future__ import annotations

from ...sqlite_schema import (
    DDL,
    MAX_BLOB_BYTES,
    PROFILE_PLAIN,
    PROFILE_RICH,
    SCHEMA_VERSION,
    SNAPSHOTS_NOTE,
    connect,
    ensure_schema,
    iter_tables,
    migrate,
    schema_present,
    schema_version,
)

__all__ = [
    "DDL",
    "MAX_BLOB_BYTES",
    "PROFILE_PLAIN",
    "PROFILE_RICH",
    "SCHEMA_VERSION",
    "SNAPSHOTS_NOTE",
    "connect",
    "ensure_schema",
    "iter_tables",
    "migrate",
    "schema_present",
    "schema_version",
]
