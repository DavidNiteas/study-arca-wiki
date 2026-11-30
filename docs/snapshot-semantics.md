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
| Page | `page_id`、`parent_id`、`order_rank`（组内排名）、`title`、`content_profile`、`content`（`wiki-content/v1` 规范化 AST，**已剥除 Native Extension 块**）、`file_ids`（**有序**） |
| File | `file_id`、`owner_page_id`、`filename`、`media_type`、`size`、`sha256` |
| Relation | `relation_id`、`source`、`target`、`type`、`anchor` |
| Alias | `scope`、`alias`、`target` |

### 3.2 **不**进 `semantic_hash`（契约 §3 明文清单 + 实现口径）

| 字段 | 为什么 |
|---|---|
| `revision`（Page/File，P13-4 的 `rev-<hex>`） | 派生修订，物理事实；进哈希会让「内容没变但重算一次」都改语义 |
| `locations` / `locations_note` | 宿主物理位置 |
| `source_page_id` / `source_revision` / `projected` | 生成元数据与产物标记（D5/D14）；`projected` 见 P15-14（快照不携带 provenance） |
| 物理 token / 路径 / mtime / 显示 URL | 契约 §3 明文 |
| `order` 字面值 | 只作诊断；哈希用组内排名（见 §4） |
| `created_at` / `parent` / `trigger` | 链上位置，不是语义 |
| `consistency` | 观测证据；跨宿主**分别报告**（契约 §1） |
| `coverage` / `degradations` / `unresolved` | 观测覆盖与诊断，不是语义 |
| **`extensions`（Native Extension）** | 契约 §3「单独形成 extension_hash，不能悄悄混入 Portable Core」——见 §3.3 |

跨对象同值不复制：File 的成员由 `File.owner_page_id` 派生、排列由 `Page.file_ids` 维护，
两边都进投影（归属进书架维、排列进内容维），但不复制第三份。

### 3.3 Native Extension：单列 `extensions` + `extension_hash`（P15-15 / 契约 §1 已修订）

`native_extension` 块**从 Portable Core 剥出**，按块路径单列进 `semantics.extensions`：

```json
{"page_id": "page_a", "path": "/blocks/1", "block_id": "b_ext",
 "extension_type": "feishu:unknown-block", "native_version": "1",
 "payload": "{\"v\":{\"a\":[1,2.5]}}", "extension_hash": "<64 hex>"}
```

- `path` = 块在页 AST 里的 JSON-pointer 位置（保留块序信息，可原位插回）；
- `block_id` = **受承诺的 Rich 块锚点**（Plain 解析所得是临时编号，恒 `null`）：不存它，
  指向 `block:<page_id>:<block_id>` 的引用往返即断（契约 §3「受承诺的 Rich 锚点不可剔除」）；
- `payload` = 宿主数据的 **JCS 文本**：语义投影禁浮点，而宿主 payload 可能含浮点——存文本
  既保真又不把浮点带进文档数值空间；`fallback` 是展示替身（BlockAST §4），随块剥离不存；
- `extension_hash = SHA256(JCS({extension_type, native_version, payload}))`；
- `extensions` **不进** `tree_hash`：扩展差异不改变 `semantic_hash`，只影响扩展比对（§8）；
- 还原时 `path` 必须落在块数组（`blocks`/`children`/`items`）且不越界，payload 走严格读
  （拒 `NaN`/`Infinity`）——外来文档不享有宽松通道（P15-21）。

### 3.4 排序（契约 §1：数组顺序是语义）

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

快照只保存**派生 AST**，所以从语义还原 Plain 页时以 rich 承载同一 AST（能力升级，内容不丢）。
`diff` 把 **plain→rich** 视作**预期能力升级**：记入 `expected_degradations`，不算元信息差异、
不阻断等价（P15-16）；**rich→plain** 丢锚点能力，仍报 `content_profile_changed`。
因此契约 §5 往返的证明范围是：*profile 不变的空间两段都必须 equivalent；plain→rich 升级空间在
预期声明下 equivalent*（`test_snapshot_judgments.py::test_section5_roundtrip_*`）。

还原产物的 `revision` 用哨兵 `rev-snapshot`（记录层要求非空，不进任何哈希）；`locations` 置空并
写明「字节按 sha256 从 CAS 物化」；`projected` 一律 `False`——**快照不携带 provenance，回收判定
不得从快照继承**（P15-14，P1.6/P1.7 前置约束）。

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
| `metadata` | 标题、`content_profile`、别名（scope + 解析目标） | `metadata_diff`（P15-4 / 契约 §4 已修订） |

外加四条「不得报等价」：

1. 任一维度 `unproven`（`coverage.unobserved` 声明未观察，或旧样本没有 coverage 声明）；
2. 两个快照有一个是 `mixed`（或未声明 consistency）——`consistency_warnings` 分别报告；
3. 有未预期降级（`unexpected_degradations`）或未解析核心引用；
4. 两侧 `spec_version` 不同 → `spec_version_mismatch` + `unproven`（P15-18）。

`overall = different`（任一维实测不同）→ 否则有 unproven/mixed/降级/未解析/版本不符则 `unproven` → 否则 `equal`。
`equivalent = (overall == "equal")`。每行判例都断言三维分项，而不是只看一个 `tree_hash`。

**Native Extension**：Portable Core 已剥除扩展块（§3.3），`diff` 另比 `semantics.extensions`
的 `(path, block_id, extension_hash)` 三元组集合（`extensions_diff` 给前后对照，不序列化）。
两侧都在 `degradations` 里**逐项**声明过该页扩展差异（`kind` 以 `native_extension` 开头且
`object_id == page_id`，或结构化 `pages: [page_id, …]` 命中——**不做 detail 子串匹配**，P15-12）
才算预期损失（进 `expected_degradations`，不影响任何维度结论与 `semantic_hash`），否则进
`unexpected_degradations` 并使 `overall=unproven`。

`expected_degradations` 是 `wiki-diff/v1` 的**正式字段**（契约 §4 已修订，P15-19b）：记录双方已声明的
预期损失（双方声明的扩展差异、plain→rich 能力升级）。它必须可见——否则会出现「`equivalent=true`
但两哈希不同、报告却无解释」；但它**不阻断**等价、不改任何维度结论。

`semantics.unresolved` 的两种形状用 `kind` 区分（P15-20）：`derived_reference`（Plain 派生解析的
未解析引用：`page_id` + `reference`）与 `structural`（`validate_space` 的 unresolved 级 Violation：
`object_id` + `code` + `detail`）。任一非空 ⇒ `unproven`。

## 9. 本批边界

- **不做** restore 的 CLI/物理物化（P1.6）：`model_from_semantics` 只重建语义。
- **不采** `consistency.source_revisions`（恒 `{}`，等于「未声明」）；适配器给什么就记什么。
- **不裁定**异构翻译保真（契约 §7 末段：判据只服务同一逻辑 Space 的自有实现）。
- **不换** store 的 `gc.canonical_json`（P14-9 已注明等价，P1.9 再统一）。
- **前置校验**：结构错误的空间不签发快照（`invalid_tree`）；悬空引用只登记不拒收（P15-17）。
- **provenance 不继承**：`projected` 等生成元数据不进快照，回收判定不得据快照继承（P15-14）。

## 10. scope（P1.10 R1）：子树快照

- 信封可选字段 `scope`：缺省 / `full` = 全 Space；`subtree:<page_id>` = 只冻结该 Page 子树。
  `full` 时**不写**该字段（既有快照字节与摘要不变）。
- 子树语义投影 = 用 `subtree_model(model, page_id)` 收窄模型后再走同一套投影：
  页 = 该页 + 子孙（子树根 `parent_id=None`）；文件 = owner 在子树内；关系 = 两端都在
  子树内（外部地址视为「在」，跨边界排除）；别名 = 目标在子树内。
- `semantic_hash` 按子树算（不是全 Space）；`semantics.root_page_id` 必须等于子树根。
- 账本行同带 `scope`（`full` 省略），父指针按 scope 各自成链；`snapshot list` 的 `head`
  仍指全 Space 链，子树链用 `head_of(scope)` / `walk_of(scope)`。
- 对账：同 scope 正常三维对账；scope 不同（子树 vs 全树 / 两棵不同子树）一律
  `overall=unproven` + `consistency_warnings[].code=scope_mismatch`，不产出 diff 列表。
