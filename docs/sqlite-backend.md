# SQLite 后端（P1.9 · 最小读写）

> 权威映射：`_dev/archive/wiki-foundation/source/_dev/wiki-foundation/物理映射-数据库.md` §1。
> 契约：`契约-Adapter.md` §1（能力声明诚实性）、§12.3（读取一致性等级）。
> 本文件回填路线图 P1.9 的 DDL TBD，并登记本批偏离。

## 1. 落位

```text
arca_wiki/sqlite_schema.py        共享内核：DDL / connect / 字节上限（adapters + store 共用）
adapters/sqlite/schema.py         适配器侧入口（转导出共享内核符号）
adapters/sqlite/backend.py        inspect / load_space / save_space / read_blob*
store/sqlite_impl.py              SqliteCas / SqliteLedger / SqlitePins / SqliteStore
```

为什么 store 类不在 `adapters/sqlite/store_impl.py`：`adapters` 与 `store` **互不 import**
是 P1.4 起的架构铁律（`tests/test_adapter_architecture.py`、
`tests/test_store_architecture.py`）。SQLite 的表形状同时被两侧需要，因此按
`fsops` 的先例提升为包根共享内核；store 侧实现（实现 `CasStore`/`Ledger`/`PinStore`）
留在 store 包内，适配器只依赖 core + 共享内核。闸门只**登记**新增依赖
（`sqlite3`、`arca_wiki.sqlite_schema`），没有放宽任何层禁。

## 2. DDL（TBD 回填）

每连接：`PRAGMA foreign_keys = ON`；创建时 `PRAGMA user_version = 2`（v1→v2 迁移 = `pages` 补 `generated` 列，见 §6 P19-12）；
`journal_mode = DELETE`（不落 `-wal`/`-shm`，复制 `.db` 即复制整个 Space）。

```sql
CREATE TABLE IF NOT EXISTS spaces (
    space_id TEXT PRIMARY KEY,
    root_id TEXT NOT NULL,
    revision TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pages (
    space_id TEXT NOT NULL,
    page_id TEXT NOT NULL,
    parent_id TEXT,
    order_key TEXT NOT NULL,
    title TEXT NOT NULL,
    profile TEXT NOT NULL CHECK (profile IN ('plain-markdown/v1', 'rich-block/v1')),
    body TEXT NOT NULL,           -- Plain = 原 Markdown 文本；Rich = AST 的规范 JSON
    revision TEXT NOT NULL,
    generated INTEGER NOT NULL DEFAULT 0 CHECK (generated IN (0, 1)),  -- P1.10 R3
    PRIMARY KEY (space_id, page_id),
    FOREIGN KEY (space_id, parent_id) REFERENCES pages (space_id, page_id)
);

CREATE TABLE IF NOT EXISTS files (
    space_id TEXT NOT NULL,
    file_id TEXT NOT NULL,
    owner_page_id TEXT NOT NULL,
    file_order INTEGER NOT NULL CHECK (file_order >= 0),
    filename TEXT NOT NULL,
    mime TEXT NOT NULL,
    size INTEGER NOT NULL CHECK (size >= 0),
    sha256 TEXT NOT NULL CHECK (length(sha256) = 64),
    projected INTEGER NOT NULL DEFAULT 0 CHECK (projected IN (0, 1)),
    locations_note TEXT,
    source_page_id TEXT,
    source_revision TEXT,
    revision TEXT NOT NULL,
    PRIMARY KEY (space_id, file_id),
    FOREIGN KEY (space_id, owner_page_id) REFERENCES pages (space_id, page_id)
);

CREATE TABLE IF NOT EXISTS file_blobs (
    space_id TEXT NOT NULL,
    file_id TEXT NOT NULL,
    bytes BLOB NOT NULL,          -- 文件原始字节在库内（单文件可移植性）
    PRIMARY KEY (space_id, file_id),
    FOREIGN KEY (space_id, file_id) REFERENCES files (space_id, file_id)
);

CREATE TABLE IF NOT EXISTS relations (
    space_id TEXT NOT NULL,
    relation_id TEXT NOT NULL,
    source_kind TEXT NOT NULL,
    source_id TEXT NOT NULL,
    target_kind TEXT NOT NULL,
    target_id TEXT NOT NULL,
    type TEXT NOT NULL,
    anchor TEXT,
    PRIMARY KEY (space_id, relation_id)
);

CREATE TABLE IF NOT EXISTS aliases (
    space_id TEXT NOT NULL,
    scope TEXT NOT NULL,
    alias TEXT NOT NULL,
    target_kind TEXT NOT NULL CHECK (target_kind IN ('page', 'file')),
    target_id TEXT NOT NULL,
    PRIMARY KEY (space_id, scope, alias)
);

CREATE TABLE IF NOT EXISTS snapshots (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    snap_id TEXT UNIQUE,
    kind TEXT NOT NULL CHECK (kind IN ('snapshot', 'compress', 'pin')),
    label TEXT,
    trigger_json TEXT,
    parent TEXT,
    semantic_hash TEXT,
    recovery_payload_json TEXT,
    created_at TEXT NOT NULL,
    line_bytes BLOB NOT NULL      -- 权威记录（encode_record 的 JSONL 行）
);

CREATE TABLE IF NOT EXISTS pins (
    space_id TEXT NOT NULL,
    target_kind TEXT NOT NULL CHECK (target_kind IN ('snapshot', 'object')),
    target_id TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    added_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (space_id, target_kind, target_id)
);

CREATE TABLE IF NOT EXISTS cas_blobs (
    sha256 TEXT PRIMARY KEY CHECK (length(sha256) = 64),
    bytes BLOB NOT NULL,
    size INTEGER NOT NULL CHECK (size >= 0)
);
```

索引：`pages(space_id, parent_id, order_key)`、`files(space_id, owner_page_id, file_order)`、
`relations(space_id, source_kind, source_id)`、`aliases(space_id, target_kind, target_id)`。

## 3. 读写语义

### 3.1 save_space（全量物化）

1. **先验证**：`validate_space` 的 error 直接拒（`invalid_tree`）；文件字节按
   `FileRecord.sha256/size` 校验（显式 `blobs` > 库内既有 `file_blobs` > 拒绝），
   超 `MAX_BLOB_BYTES` 拒绝（`object_write_failed`）。以上全部发生在开库写之前。
2. **一个事务**：`BEGIN IMMEDIATE` → 事务内 `PRAGMA defer_foreign_keys = ON` →
   先整体删（aliases/relations/file_blobs/files/pages/spaces）→ 再整体插。
   - 先整体删后整体插（不是 upsert）：全量物化语义最直白，残留行不会悄悄活着。
   - `defer_foreign_keys` 让自引用外键不阻碍「子行先被删」。
   - 页仍按**父先序**插入（`_parent_first`），环/悬空父尽早暴露。
3. 条件写：`expected_revision` 在事务内比较 `spaces.revision`，不符即
   `revision_conflict`（一字节不改）；目标库不存在时条件写不能凭空成立，同样拒绝。
   P1.10 R2 追加 `expected_file_sha256={file_id: sha256|"absent"}`：同一事务内逐行比较
   `files.sha256`（行级乐观锁），任一不符整体回滚。
4. 目标库若已属于另一个 Space → `invalid_tree`（对齐目录后端「拒绝覆盖别人的 Space」）；
   `spaces` 多行（>1）同样在写入口以 `SELECT count(*)` 前置拒绝（P19-8 / D4 终修），
   删除仍按 `WHERE space_id` 限定，不跨 Space 误删。
5. 返回值 `SaveResult.consistency = "transaction-atomic"`（写入侧标签，不是读取等级）。

### 3.2 load_space

- 读路径**不创建**空库：文件不存在 → `sqlite_missing`；无表结构 → `sqlite_unreadable`
  / `sqlite_schema_missing`。
- 读取在一个事务内完成；事务前后各读一次 `PRAGMA data_version`。
- 一致性等级（契约 §12.3）：
  - 默认 `mixed`（未声明无外部写者）；
  - `trusted_window=True` 且 `data_version` 未变 → `observed`；
  - `atomic` 恒不支持（SQLite 事务是库内一致读，不是卷级单时刻快照）。
- 修订复算：Page/File/Space 修订都由内容派生（见 §4），与库内列不一致时记
  `*_revision_mismatch` notice，并以派生值返回（不静默相信可被外部改写的列）。
- 结构校验仍走 core `validate_space`；文件字节缺失/不符 → `file_missing` /
  `file_hash_mismatch`（`verify_files=False` 时跳过字节核对）。
- 一个库文件只承载一个 Space：`spaces` 多行 → `multiple_spaces_in_file`。

### 3.3 单文件可移植性

`file_blobs` + `cas_blobs` + `snapshots` + `pins` 全部在同一个 `.db` 文件里；
`journal_mode=DELETE` 不产生旁文件。验收：复制 `.db` 后 `load_space` 的修订、
正文、文件字节与 `semantic_hash` 均一致（`test_sqlite_acceptance.py`）。

**WAL/DELETE 取舍（P19-11）**：选 `DELETE`（回滚日志）是为了保住「一个 `.db` 即整个
Space」这张王牌——WAL 会留下 `-wal`/`-shm` 旁文件，复制单文件就不再等于复制 Space，
本批 P1-09 判据随之失效。代价：

- 没有 WAL 的「读写并发」：写事务持 `EXCLUSIVE` 锁，其它写者排队；普通读不被阻塞
  （实测 `journal_mode=DELETE` 下读仍可进行，只是与写提交互斥）。
- 写放大/吞吐低于 WAL，适合「单写者 + 显式提交」的链基座，不适合高频并发写。

P1.6+ 若出现并发读需求，可改为 `PRAGMA journal_mode=WAL`（一行连接级配置），但那是
**语义变更**：必须同步改「单文件可移植」判据、关闭/检查点旁文件、并重新登记验收；
本批不预支该变更。

### 3.4 schema 版本与读路径迁移（P2-1 终修）

`SCHEMA_VERSION` 记录在 `PRAGMA user_version`（当前 v2）。**读路径**在打开后检测
`user_version < SCHEMA_VERSION` 时自动执行加列迁移（`BEGIN IMMEDIATE` 内
`ALTER TABLE pages ADD COLUMN generated ... DEFAULT 0` + 版本号），提交后再做只读事务：

- 迁移是**加列 + 默认值**的幂等 DDL，不删列、不改既有列；失败则整体回滚；
- 只读介质/权限不足等无法写时，`load_space` 返回 `schema_outdated`（附
  「调用 `connect(create=True)` 或专用迁移命令」提示），`load_subtree_model` 抛
  `invalid_tree`（不再裸抛 `OperationalError`）；
- 读旧库的语义：旧数据原样保留，`generated` 一律 `False`（v1 没有该标记）。

## 4. 修订口径（P13-4）

- **Page**：`sha256(canonical_json{page_id,parent_id,order,title,content_profile,body,file_ids})`
  前 16 位 → `rev-<16hex>`。`body` 对 Plain 是原 Markdown 文本，对 Rich 是 AST 规范 JSON。
- **File**：`rev-<sha256 前 16 位>`（实际字节摘要派生）。
- **Space**：页（id/rev/parent/order）+ 关系 + **规范 AliasRecord 行**的规范摘要前 16 位。
  别名先归一成 `AliasRecord(scope, alias, "page|file:<id>")` 再参与摘要，保证
  「保存时的页别名」与「读取时的 aliases 表行」得到同一个 Space 修订。
- 两套修订词表继续并存（deviation P13-16）：core 的 `RevisionSequence` 产出
  `rev-<数字>`（测试夹具），物理层产出 `rev-<hex>`（后端真实修订）。本批未做命令层统一。

## 5. 能力声明（inspect）

| 能力 | 声明 | 依据 |
|---|---|---|
| 写入原子性 | `transaction-atomic` | 单库 `BEGIN IMMEDIATE` 全量提交/回滚 |
| 读取 `atomic` | `False` | 无卷级单时刻快照 |
| 读取 `observed` | `conditional` | 调用方声明无外部写者 + `data_version` 未变 |
| 读取 `mixed` | 默认 | 未声明时唯一的诚实等级 |
| 条件写 | `supported` | 事务内比较 `spaces.revision` |
| BLOB 上限 | 100 MiB | 超限拒绝，不截断 |
| 派生索引 | 不落（P14-14） | 只存权威表；账本/CAS/pins 可重建 |

## 6. 本批偏离（P19-n）

| 编号 | 内容 | 理由 | 裁决 |
|---|---|---|---|
| **P19-1** | DDL 落共享内核 `arca_wiki/sqlite_schema.py`；store 实现在 `store/sqlite_impl.py`，**不是**任务字面的 `adapters/sqlite/store_impl.py` | adapters 与 store 互不 import；两侧都需要同一份表形状。闸门只登记 `sqlite3` 与 `arca_wiki.sqlite_schema` | 已采纳（等价落位） |
| **P19-2** | 父引用外键：复合 FK + 每连接 `foreign_keys=ON`；写事务内 `defer_foreign_keys=ON`，删除整表、插入父先序 | 自引用 FK 对「先删父」敏感；defer 让全量替换不受删序阻碍，父先序让环/悬空父尽早失败 | 已采纳 |
| **P19-3** | 大对象上限 `MAX_BLOB_BYTES = 100 MiB`；超限 `object_write_failed` / `invalid_tree` | 契约要求「BLOB 超后端上限时拒绝」；100 MiB 覆盖常规附件且避免单库膨胀 | 已采纳；如需调整改共享内核常量 |
| **P19-4** | 修订：保存时派生写入，读取时复算并比对（notice 不一致） | 内容派生让 `load → save → load` 稳定；复算不静默相信可被外部改写的列 | 已采纳 |
| **P19-5** | 一致性：写 `transaction-atomic`；读 `atomic=False` / `observed` 有条件 / 默认 `mixed` | 契约 §12.3 要求；SQLite 事务不覆盖库文件外部字节写者 | 已采纳 |
| **P19-6** | 别名物理住址归一：页别名入库 `aliases`（Space scope），读回统一 `AliasRecord` | 语义合表与目录站同口径（page.json vs aliases.json 的同款归一）；diff 仍三维等价 | 已采纳 |
| **P19-7** | `FileRecord.locations` 由库内位置派生（`{"kind":"sqlite-blobs","path":"<space>/<file>"}`）；原始宿主路径不进库 | 契约语义投影不保存宿主路径/修订；字节权威在 `file_blobs` | 已采纳 |
| **P19-8** | 一个库文件只承载一个 Space（`spaces` 多行即结构错误；`save_space` 写入口 `count(*)>1` 前置拒绝） | P1.9 最小读写；跨 Space 需要显式命名空间，不在本批引入；写前拒绝避免多行库被静默压成单行（D4） | 已采纳 |
| **P19-9** | 账本 `line_bytes` 为权威 + 展开列查询；CAS 整块 BLOB；pins 整表替换 | `read_ledger` 一套读口径不漂移；BLOB 后端的天然形态 | 已采纳 |
| **P19-10** | 不落派生索引；`rebuild` 性质沿用 P14-14 | 路线图 P1.9 只要求最小读写；索引可重建性已在 P1.4 锁定 | 已采纳 |
| **P19-11** | `journal_mode=DELETE`（非 WAL）：保单文件可移植（无 `-wal`/`-shm`）；代价是无 WAL 并发读、写事务 `EXCLUSIVE` 阻塞（读实测不被阻塞） | P1-09 判据「复制 `.db` 即整个 Space」依赖无旁文件；并发读需求未出现。改 WAL 需同步改单文件判据与验收 | 已采纳（D6 终修登记） |
| **P19-12** | DDL v2：`pages.generated` 列（P1.10 R3）；`ensure_schema` 对老库幂等 `ALTER TABLE ... ADD COLUMN ... DEFAULT 0` | Page 级生成视图标记需要落库；`SCHEMA_VERSION` +1 并给出迁移，不重建表 | 已采纳（P1.10） |
| **P19-13** | 子树读取 `load_subtree_model`：页/文件用递归 CTE 过滤；关系/别名按 `(kind,id)` 端点过滤（跨边界排除，外部地址保留） | P1.10 R1 的 SQLite 侧实现；语义投影与目录站同口径（`semantic_hash` 一致，见 `tests/test_sqlite_subtree.py`） | 已采纳（P1.10） |
| **P19-14** | 按类型检索 `list_files(db, media_type=?, schema_filter=?, owner_page_id=?)`：`mime` 走 SQL WHERE；`schema_filter` 读 `file_blobs` 顶层 `schema` | P1.10 R4；lint 按类型找卡。参数名 `schema_filter` 避免与 `sqlite_schema` 概念混淆 | 已采纳（P1.10） |
