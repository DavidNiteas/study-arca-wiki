# 三层适配（P1.10 · 底座为业务层补齐的缺口）

> 本文件是**纯文档**：登记第三层（Session/Network/叙事）概念到第二层（wiki 底座）
> 的承载关系，以及底座为此新增的四个缺口（R1–R4）的落地口径。
> 设计来源：`_dev/ark-refoundation/research/p2-session-design.md`（Session 元类定稿）、
> `research/p2-domain-model-draft.md` v4 §3.3（叙事层 section/chapter/book）。
> 本文件不改码；实现细节以源码与 `docs/snapshot-semantics.md` / `docs/sqlite-backend.md` 为准。

## 0. 三层是什么

```text
第三层  业务工作组织：Session（会话元类）/ Network（关系网）/ 叙事（Book→Chapter→Section）
第二层  底座原语：Page / File / Relation / Alias + 快照账本 + CAS
第一层  物理后端：本地目录（默认）| SQLite（单文件 .db）
```

第三层**不新建存储引擎**：每个概念都落在第二层已有的原语上；第二层不认识业务语义，
只提供「可寻址、可冻结、可对账」的凭证。R1–R4 是第二层为第三层新增的四个能力。

## 1. 第三层概念 → 第二层承载

| 第三层概念 | 第二层承载 | 物理落位（目录后端） | SQLite 承载 |
|---|---|---|---|
| Session | Page 子树（session-slug 目录 + page.json + 子页） | `<project>/<session-slug>/page.json` + 子目录 | `pages` 表按 `parent_id` 形成子树 |
| Session 卡 | `files/session.json`（推荐；见 §1.5）或 `page.json`（仅呈现兼容） | `files/session.json` | `files` 行（mime=application/json）+ `file_blobs` |
| Session 归档 | **子树快照**（R1 新增）+ `archive/vN.json` | `archive/vN.json`（不可变文件）+ 账本 `scope=subtree:<id>` 行 | `snapshots.line_bytes` 中的同一账本行；归档切片文件落 `file_blobs` |
| Network | `files/network.json`（nodes + edges JSON） | `<page>/files/network.json` | `files` 行（mime=application/json）+ `file_blobs` |
| Network node | `network.json` 内条目（非独立 Page） | 同上（JSON 数组元素） | 同上 |
| Episode 事件流 | Page 级或项目级追加日志（`events.jsonl`） | 追加写文件（`events.jsonl`） | `file_blobs` 中追加式 BLOB（账本式追加由业务层维护） |
| Section（叙事） | 底座 Relation 引用（`chapter → episode#anchor`） | `.wiki/relations.json` 的 `RelationRecord` | `relations` 表（source/target/type/anchor） |
| Chapter | Chapter 卡（`files/ch-N.json`）+ 不可变 rev 文件 | `files/ch-N.json` + `plan/rev-N.json` | `files` 行 + `file_blobs` |
| Book | Book 卡 + plan/rev 文件 + `projected` 投影 | `files/bk-N.json` + `plan/` + 投影文件（`FileRecord.projected=True`） | `files.projected=1` |
| 叙事级 network | 同 `network.json` 格式（nodes=叙事节点，edges=叙事逻辑关系） | 同上 | 同上 |

**两条边界规则**（与第二层现有不变量一致，不是新规则）：

1. **单向引用**：叙事/Network 可以引用存储层对象（Relation / 文件内 `ref`），存储层对象
   不得反向引用叙事对象——否则会产生「这条陈述属于第 3 章」的伪归属。
2. **投影不手改**：Book/Chapter 的投影文件打 `FileRecord.projected=True`（Page 级聚合页打
   `PageRecord.generated=True`）；人改属改生成物，下一轮受管写入按投影重生成，load 仍如实
   报告当前字节（`generated_pages` notice）。

## 1.5 三层抽象栈 vs 01 §2.2 包含层级

01 §2.2 的「五层词汇」是**包含/所有权层级**（arca 根 → Space 书架 → Project 项目 →
Page/File → 派生索引），回答「东西放在哪、属于谁」；本文件的「三层」是**抽象栈**
（第一层物理后端 / 第二层底座原语 / 第三层业务组织），回答「谁提供什么能力」。
两者正交，不是同一根轴上的「再加一层」：

| 01 §2.2 包含层级 | 与三层抽象栈的关系 |
|---|---|
| arca 根 | arca 业务层自己的登记簿；不进入 wiki 三层栈，也不新增 wiki 原语 |
| Space 书架 | 物理库的**装载单位**（一个目录 / 一个 `.db`）；第一层与第二层的边界 |
| Project 项目 | **第二层上的业务 Page 子树**（`project_id` + `record.json` + 根页）；不是新原语、不是新层 |
| Page / File | 第二层原语 |
| 派生索引 | 第二层派生视图（不落第二份可写权威） |

**Session 与 Project 的关系**：Session 是 Project Page 子树**内部**的又一层 Page 子树
（01 §2.2 的项目层不因 Session 增加新层）。包含关系为
`Space > Project 子树 > Session 子树 > Page/File`；Session 不拥有独立 `project_id`，
也不单独占一个 Space（它靠子树快照 R1 取得自己的冻结凭证）。

**Session 卡落位**：按 01 §2.3「卡 = `files/` 下 record JSON，机器权威在 File」，
Session 卡应落 `files/session.json`（File 权威）；`page.json` 只承载呈现身份
（title/slug），不承担机器权威。§1 表里的书写以本节为准：**推荐
`files/session.json`**，`page.json` 仅作呈现/兼容。

## 2. R1 · 子树快照（Session 归档的冻结凭证）

### 2.1 接口

```text
aw snapshot create <space> --label <l> [--parent <snap>] [--subtree <page_id>]
```

- 省略 `--subtree`：`scope=full`（全 Space，行为与 P1.9 完全一致）。
- 给 `--subtree`：`scope=subtree:<page_id>`，语义投影只取该 Page 及其子树。
- 两者**共存同一账本**：`scope` 字段区分；父指针按 scope **各自成链**（全 Space 链与
  每个子树链互不干扰），`snapshot list` 的 `head` 仍指全 Space 链的末条活跃快照。

### 2.2 语义投影的过滤口径（`snapshot/document.py::subtree_model`）

| 对象 | 过滤规则 |
|---|---|
| pages | `page_id` 自身 + 全部子孙（`parent_id` 派生）；子树根在收窄模型里 `parent_id=None`（单根不变量），这是有意的边界归一 |
| files | `owner_page_id` 落在子树内 |
| relations | 两端都落在子树内（外部地址视为「在」）；**跨边界关系被排除**（子树快照不替外部对象作证，也不把悬空端点带进 `unresolved`） |
| aliases | 目标落在子树内的独立别名；Page 自带别名随 Page 携带 |

`semantic_hash` 按**子树语义投影**计算（不是全 Space）；信封增写 `scope`
（`full` 时省略该字段，既有快照字节不变）。快照文档的 `semantics.root_page_id`
必须等于子树根（`SnapshotDocument.from_mapping` 复核）。

### 2.3 对账语义

| 对比 | 结论 |
|---|---|
| 子树 vs 同 scope 子树 | 正常三维对账（`wiki-diff/v1`） |
| 子树 vs 全树 / 两棵不同子树 | **不可对账**：所有维度 `unproven`，`consistency_warnings` 给 `scope_mismatch`，不产出任何 diff 列表（否则全是 `page_removed` 假差异） |

### 2.4 SQLite 站实现

`adapters/sqlite/backend.py::load_subtree_model` 用**递归 CTE** 取子树：

```sql
WITH RECURSIVE sub(page_id) AS (
    SELECT page_id FROM pages WHERE space_id = ? AND page_id = ?
    UNION
    SELECT p.page_id FROM pages p JOIN sub ON p.parent_id = sub.page_id
    WHERE p.space_id = ?
)
```

- 页：`WHERE page_id IN (SELECT page_id FROM sub)`；
- 文件：`WHERE owner_page_id IN (SELECT page_id FROM sub)`；
- 关系/别名：端点列是 `(kind, id)` 两列，按引用种类过滤（跨边界排除，口径与目录后端同）；
- 子树根同样按根处理（`parent_id=None`）。

**一致性验证**：同一 Space 落进目录站与 SQLite 站后，对同一子树打的快照
`semantic_hash` 相同（`tests/test_sqlite_subtree.py::test_sqlite_and_fs_subtree_semantics_produce_same_hash`）。

## 3. R2 · 文件级条件写（乐观锁）

### 3.1 原语

```python
fsops.write_guarded(root, relative, data, if_match_sha256=...)
```

- `if_match_sha256=<64hex>`：目标当前字节摘要必须相等，否则 `revision_conflict`；
- `if_match_sha256=fsops.MATCH_ABSENT`（`"absent"`）：要求目标不存在（归档切片「只创建一次」）；
- 条件复核与 `os.replace` 之间仍有极短窗口：这是**单写者乐观锁**，不是跨进程互斥
  （与 fsops 其余 TOCTOU 口径一致，不夸大）。

### 3.2 接线

| 面 | 接口 | 判定对象 |
|---|---|---|
| 账本追加 | `ledger.append_snapshot(..., if_match_sha256=...)` / `append_pin_event(...)` | 账本当前字节摘要（FS）/ `line_bytes` 拼接摘要（SQLite） |
| pins 替换 | `pins.save(pins, if_match_sha256=...)` | FS：`pins.json` 原始字节 sha256；SQLite：`Pins.digest()` |
| 目录覆盖写 | `save_space(..., expected_sha256={相对路径: sha\|"absent"})` | 逐目标前像（全部复核通过才暂存/发布） |
| SQLite 覆盖写 | `save_space(..., expected_revision=..., expected_file_sha256={file_id: sha\|"absent"})` | 事务内比较 `spaces.revision` + 逐行比较 `files.sha256` |

条件写失败**不留半套**：目录后端在任何暂存/发布之前拒绝；SQLite 事务回滚。

## 3.5 P7 性能批：校验目录缓存 + 增量写（目录后端）

### 3.5.1 `.wiki/catalog.json`（`wiki-catalog/v1`）

```text
{"schema": "wiki-catalog/v1", "entries": [{path, size, mtime_ns, sha256, verified_at}, ...]}
```

- **读侧**（`load_space(verify_files=True)`）：先 `fsops.stat_guarded` 比对 `(size, mtime_ns)`；
  一致 → 信任目录里的 sha256（不读字节）；不一致/无条目 → 读文件重算并记回。
  `--deep` 或 `SA_DEEP_VERIFY=1` 跳过命中、全量重算（同时修复过期条目）。
- **写回**：`catalog_write=True` 才在**读窗口之外**写（避免被一致性指纹当成「窗口内改动」）；
  内容不变时不落盘。`save_space` 自己维护目录（发布后按新 stat 记条目）。
- **口径**：命中不是「刚刚验证过」。`LoadResult.file_verify` 给
  `mode`（`full`/`catalog`/`skipped`）、`hits`、`hashed`、`hash_at{oldest,newest}`；
  一致性等级不因此升级（开放目录仍是 `mixed`）。
- **失效**：文件损坏/schema 不符 → `status=unusable`，退化全量并重建，不报错阻断。

### 3.5.2 增量写（`save_space`）

- 每个产物先判「磁盘是否已经是目标字节」：目录 `stat+sha` 命中 → 跳过；否则读盘逐字节比较；
  相同跳过、不同才暂存/发布。`File` 字节只在**需要写**时才取（`payload_filter` 第一遍问落点）。
- `SaveResult.published` = 真正发布；`skipped` = 跳过集。后像校验只回读**发布过**的路径
  （§12.2 前提：跳过项由「目录命中」或「逐字节相同」担保）。
- **缺字节 → 无条件重写**（自愈语义保留）；要写的字节写前仍按声明 sha256/size 校验，
  不符即 `invalid_tree`（失败封闭性不变）。
- `prune` / `stale_managed_artifact` 仍以模型全量产物为基准；`force=True` 强制全量重写。

### 3.5.3 `.wiki/page-baseline.json`（`wiki-page-baseline/v1`，1.0.1）

```text
{"schema": "wiki-page-baseline/v1", "space_id": "...", "endorsed_at": "...",
 "entries": [{page_id, path, body_sha256, endorsed_at}, ...]}
```

- **它是什么**：页面正文的**期望声明**（不是观测缓存）。`body_sha256` 是逻辑正文摘要：
  plain 页 = 解码归一行尾后的 `index.md` 文本；rich 页 = AST 的规范 JSON（`content.json`）。
  Markdown 投影不进来（它有自己的 `projection_drift` 口径）。
- **写时机**：只有 `save_space` 在「发布 + 后像校验」都通过之后才背书；`init_space` 背书
  空根页。**读路径永远不写它** —— 这是与 catalog 的核心差别：catalog 读一次就会把篡改
  吸收成新事实（`hash` 证明不了「以前是什么」），本文件证明「受管写背书过什么」。
- **检出**：`load_space(verify_files=True)` 把模型里每页的摘要与基线比对，结果进
  `LoadResult.page_verify`（`status` = `ok`/`absent`/`unusable` + `checked`/`drifted`/
  `unendorsed`/`stale`）与 `page_body_drift` / `page_body_unendorsed` /
  `page_body_baseline_stale` notices。正文在 load 时本来就全读，摘要**零额外 I/O**；
  `--deep` 只影响 File 字节口径，不改变本项结论。
- **不是结构错误**：plain 页的 `index.md` 就是正文权威，手改是允许的编辑方式。偏离只
  报告（arca `project check` 里是 WARN，不判 FAIL）；下一次受管写把当前态背书为新基线，
  `SaveResult.page_verify.drifted_before` 如实给出「本次吞下的偏离页数」。
- **失效**：基线缺失/损坏/schema 不符 → `absent`/`unusable`，不阻断读取；下一次受管写
  重建。`endorsed_at` 对未变化的条目沿用旧值（diff 只反映真实正文变化）。

## 4. R3 · Page 级 `generated` 标记

- `PageRecord.generated: bool = False`；只在 True 时落 `page.json`（既有字节不变）；
- `save_space` 写入、`load_space` 读出并报 `generated_pages` notice；`page get/list` 回执带
  `generated` 字段；
- 手工翻转标记会改变 Page 修订（P13-4 内容派生口径包含 `page.json`），属可检测改动；
- `page.json.generated` 非布尔 → `invalid_page_meta` 结构错误；
- **不进语义投影与哈希**：翻标记不改变 `semantic_hash`（presentation 标记不是语义）；
- SQLite：`pages.generated` 列（DDL v2，老库 `ALTER TABLE ... DEFAULT 0` 自动迁移）。

## 5. R4 · 按类型检索（lint 按类型找卡）

| 后端 | 接口 | 过滤实现 |
|---|---|---|
| 目录 | `backend.list_files(root, model, file_paths, media_type=?, schema=?, owner_page_id=?)` | `media_type` 比对 manifest（精确 / `type/*` 通配）；`schema` 读 JSON 载体顶层 `schema` 字段 |
| SQLite | `backend.list_files(db, media_type=?, schema_filter=?, owner_page_id=?)` | `files.mime` 走 SQL WHERE（精确/owner）；`schema_filter` 读 `file_blobs` 的顶层 `schema` |

- 命中「按 schema 找卡」的典型用法：`--schema arca.session/1`、`--schema arca.book/1`；
- 候选 JSON 不可读/非法 → 拒绝（lint 不接受「读不出就当没有」）；
- CLI：`aw file list <space> [--page P] [--media-type T] [--schema S]`（`--page` 可省略）。

## 6. 会话侧建议调用序列（第三层如何使用这些能力）

```text
1. 创建会话：在 <project>/<session-slug>/ 下建 Page 子树（page.json + 子页 + files/）
2. 归档切片：写 archive/vN.json（write_guarded + MATCH_ABSENT，不可变）
3. 冻结归档：snapshot create --subtree <session-slug 根页> --label archive-vN
4. 引用归档：引用者记 (snap_id, semantic_hash)；需要时 snapshot show / diff 同 scope 对账
5. 卡片更新：session.json / archive/vN.json 走条件写（if_match_sha256）避免并发覆盖
6. 展示页：generated=True 的聚合页由投影生成；人改会被下一轮受管写入重生成
```

发布者只发布新归档版本、引用者只引用具体版本（git push/pull 式解耦）——底座只提供
「具体版本的冻结凭证」（子树快照 + 条件写），不做通知与强制更新。
