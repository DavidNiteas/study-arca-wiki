"""SQLite 物理后端（P1.9）：最小读写 + 账本/CAS/pins 的库内实现入口。

成员：

- `backend`：`inspect` / `load_space` / `save_space` / `read_blob*`——
  把 `pages/files/relations/aliases/file_blobs` 与 core 记录互译；
- store 侧实现（`SqliteCas` / `SqliteLedger` / `SqlitePins`）在 `arca_wiki.store.sqlite_impl`：
  adapters 与 store 互不 import，共享表形状在 `arca_wiki.sqlite_schema`。
"""

from __future__ import annotations

from . import backend, schema

__all__ = ["backend", "schema"]
