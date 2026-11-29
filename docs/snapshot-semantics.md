# snapshot 语义投影与对账（P1.5）

> 契约基准：`契约-Snapshot.md`（主）+ `契约-BlockAST.md` §1/§5/§6 + `01-目标与设计.md` §2.4/§2.5。
> 本文只写**实现口径**：哪些字段进哈希、哪些不进、排序怎么定、三维结论怎么来。
> 偏离与留白裁定见 `docs/deviations-core.md` 的 P1.5 一节。

## 1. 两个哈希，别混

| 哈希 | 是什么 | 怎么算 | 会因什么变 |
|---|---|---|---|
| `semantic_hash` | 语义 | `SHA256(JCS({space_id, root_page_id, pages, files, relations, aliases}))` | 只剩**语义**变化才变 |
| `document_digest` | 快照文档本身（链凭证） | `SHA256(JCS(信封))` | 信封任何字段（含 `created_at` / `parent` / `trigger`） |

01 §2.5 要求两者分开：同一语义在不同时刻打两次快照，`semantic_hash` 相同、`document_digest`
不同——这正是「语义哈希 ≠ 快照自身哈希」的可观察形态（`test_snapshot_store_integration.py`）。

## 2. 三层规范化（`snapshot/canonical.py`）

| 层 | 函数 | 允许的数值 | 用途 |
|---|---|---|---|
| JCS | `canonical_json` | 整数（安全区间）/ 浮点 | 通用 JCS；契约 §3 的 `canonical_json` |
| 语义投影 | `semantic_bytes` / `semantic_hash` | **仅整数**（`0 ≤ n ≤ 2^53-1` 或负安全区间） | 所有哈希与快照字节 |
| 预言机 | `canonical_json_reference` | 同 JCS | **只作测试**，与生产实现逐字节互验 |

- 浮点进语义投影一律报 `canonical_float_in_semantics`（契约 §3「数字禁止科学计数法歧义」）；
  越界整数**拒绝而非舍入**（`rfc8785` 的 safe-integer 口径与契约字面一致）。
- 键序按 **UTF-16 码元**（`rfc8785` 实现），不是 Python 的码点序——`title`/`alias`/`filename`
  会出现 emoji 与 CJK 扩展区字符，用 `json.dumps(sort_keys=True)` 会静默漂移。
- 深度上限 64：越界报 `canonical_too_deep`，不把 `RecursionError` 抛给调用方。
- 读侧 `loads_checked` 与写侧同口径：拒绝浮点/指数记法/重复键/NaN/越界整数/超深嵌套，
  外部导入的文档在**读取期**就失败，而不是被悄悄重算。

## 3. 语义投影字段清单（`snapshot/document.py`）

### 3.1 进 `semantic_hash`

| 对象 | 字段 |
|---|---|
| 空间 | `space_id`、`root_page_id` |
| Page | `page_id`、`parent_id`、`order_rank`（组内排名）、`title`、`content_profile`、`content`（`wiki-content/v1` 规范化 AST）、`file_ids`（**有序**） |
| File | `file_id`、`owner_page_id`、`filename`、`media_type`、`size`、`sha256` |
| Relation | `relation_id`、`source`、`target`、`type`、`anchor` |
| Alias | `scope`、`alias`、`target` |

### 3.2 **不**进 `semantic_hash`（契约 §3 明文清单 + 实现口径）

| 字段 | 为什么 |
|---|---|
| `revision`（Page/File，P13-4 的 `rev-<hex>`） | 派生修订，物理事实；进哈希会让「内容没变但重算一次」都改语义 |
| `locations` / `locations_note` | 宿主物理位置 |
| `source_page_id` / `source_revision` / `projected` | 生成元数据与产物标记（D5/D14） |
| 物理 token / 路径 / mtime / 显示 URL | 契约 §3 明文 |
| `order` 字面值 | 只作诊断；哈希用组内排名（见 §4） |
| `created_at` / `parent` / `trigger` | 链上位置，不是语义 |
| `consistency` | 观测证据；跨宿主**分别报告**（契约 §1） |
| `coverage` / `degradations` / `unresolved` | 观测覆盖与诊断，不是语义 |
| Native Extension 的 `payload` / `fallback` | 单列 `extension_hash`（`diff` 内），不混进 Portable Core |

跨对象同值不复制：File 的成员由 `File.owner_page_id` 派生、排列由 `Page.file_ids` 维护，
两边都进投影（归属进书架维、排列进内容维），但不复制第三份。

### 3.3 排序（契约 §1：数组顺序是语义）

- `pages` 按 `page_id` 字典序；`files` 按 `file_id`；`relations` 按 `relation_id`；
  `aliases` 按 `(scope, alias, target)`。
- `Page.file_ids` **不排序**——它是「附属文件的排列」，顺序本身是语义。
- 入口模型里字典的插入顺序不影响结果（投影自己排序）。

## 4. `order` → `order_rank`（契约 §7 末段的落法）

- 文档 page 条目保存**字面 `order`**（契约 §1 字段表要求，供诊断）。
- 进哈希前换成 `order_rank`：同一 `parent_id` 下按 `(order, page_id)` 升序的名次。
- 结论：排序键重编号但先后不变 ⇒ `semantic_hash` 相同；互换两个同级页 ⇒ 哈希不同，
  `structure_diff` 报 `sibling_order_changed`（带 `before_rank`/`after_rank`，字面 order 只作附注）。

## 5. Plain 与 Rich

| Profile | 正文权威 | 投影 | 块 id |
|---|---|---|---|
| `plain-markdown/v1` | Markdown 文本（逻辑正文） | `convert_markdown` 派生 AST | **剔除**（临时编号，契约 BlockAST §1） |
| `rich-block/v1` | `wiki-content/v1` AST | 直接规范化 | **保留**（承诺的块锚点，不可剔除） |

派生解析的 `degradations` / `unresolved_references` 进 `semantics.degradations`（带
`object_id=page_id`）与 `semantics.unresolved`——降级不静默丢弃（BlockAST §5/§7）。

快照只保存**派生 AST**，所以从语义还原 Plain 页时以 rich 承载同一 AST（能力升级，内容不丢），
`diff` 会在 metadata 维报 `content_profile_changed`（P15-6）。

## 6. 别名：一张表

`aliases.json` 的 `AliasRecord` 与 `page.json.aliases` 在语义层**合成一张表**
（page 别名按 Space scope 计，目标 `page:<id>`），三元组相同即去重。
否则同一条「旧名解析」事实会因物理住址不同被算成两种语义（P13-2 的物理分家不该影响语义）。

## 7. `recovery_payload` 与 `objects`

```text
recovery_payload = {snapshot_document: <信封在 CAS 的摘要>, objects: [<blob 摘要>…]}
```

- 形状与 P14-3 **逐字对齐**：`RecoveryPayload(**doc.payload())` 直接成立。
- `objects` = File `sha256` 按文件顺序**保序去重**（File 的 `sha256` 就是它字节在 CAS 的摘要）。
- 信封里**没有** `recovery_payload` 字段（P15-1）：把「信封自己的摘要」写回信封内部是自指。
  `SnapshotDocument.as_view()` 提供带该字段的便利视图，但**不落盘**。
- 因此链上回读只有一种校验方式：`sha256(读到字节) == payload.snapshot_document`，
  且 `semantic_hash_of(文档.semantics) == 文档.semantic_hash`。

## 8. 三维对账（`snapshot/diff.py`）

| 维度 | 比什么 | 落在哪个列表 |
|---|---|---|
| `shelf` | space/root、PageId、parent、同级**排名**、**文件归属**、独立导航关系 | `structure_diff` + `relation_diff` |
| `content_files` | Portable Core AST、有序 `file_ids`、文件名/类型/长度/字节哈希 | `content_diff` + `file_diff` |
| `metadata` | 标题、`content_profile`、别名（scope + 解析目标） | `metadata_diff`（P15-4 新增） |

外加三条「不得报等价」：

1. 任一维度 `unproven`（`coverage.unobserved` 声明未观察，或旧样本没有 coverage 声明）；
2. 两个快照有一个是 `mixed`（或未声明 consistency）——`consistency_warnings` 分别报告；
3. 有未预期降级（`unexpected_degradations`）或未解析核心引用。

`overall = different`（任一维实测不同）→ 否则有 unproven/mixed/降级/未解析则 `unproven` → 否则 `equal`。
`equivalent = (overall == "equal")`。每行判例都断言三维分项，而不是只看一个 `tree_hash`。

Native Extension：Portable Core 里剥掉 `native_extension` 块后比较；扩展清单单列摘要。
两侧都在 `degradations` 里逐项声明「本页扩展能力不同」才算预期损失（kind 以
`native_extension` 开头，`object_id` 或 `detail` 命中该页 id），否则进 `unexpected_degradations`。

## 9. 本批边界

- **不做** restore 的 CLI/物理物化（P1.6）：`model_from_semantics` 只重建语义。
- **不采** `consistency.source_revisions`（恒 `{}`，等于「未声明」）；适配器给什么就记什么。
- **不裁定**异构翻译保真（契约 §7 末段：判据只服务同一逻辑 Space 的自有实现）。
- **不换** store 的 `gc.canonical_json`（P14-9 已注明等价，P1.9 再统一）。
