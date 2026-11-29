# core 层偏离登记（P1.2 起）

> 用途：契约与实现之间**有意为之的差异**在此逐条留档，避免「偏离只活在施工报告里」。
> 后续批次（P1.3 adapters / P1.4 store / P1.5 snapshot / P1.6 CLI / P1.7 互操作）的偏离
> 继续追加到本文件，编号续排，不另开文件。
>
> 契约基准：`_dev/archive/wiki-foundation/source/_dev/wiki-foundation/`
> （契约-Page与File.md、契约-BlockAST.md、契约-Adapter.md）+ `01-目标与设计.md`。
> 原则：契约没写的不擅自发明；发明了就必须在这里登记，并给出裁决状态。

## 登记表

| 编号 | 内容 | 理由 | 裁决 |
|---|---|---|---|
| **D1** | 新增 `core/errors.py`（蓝图模块列表未列） | `Violation` 需跨模块共享；`OrderExhausted` / `CommandRejected` 等异常必须有单一归处 | 已采纳（P1.2） |
| **D2** | ID 双档校验：记录层只要求命名空间前缀 + 安全字符集；严格 26 位 Crockford 形状仅用于自生成 ID 自检 | 契约 §1 称 ID「不透明字符串」，必须容纳 `page_root` / `page_a` 这类手写与外部导入 ID | 已采纳（P1.2） |
| **D3** | plain Profile 的 `content` 在记录里是裸 `str`（rich 是 `Document`） | 契约 §2 只写「当前 Profile 的逻辑正文」，未规定 plain 的 JSON 载体 | 已采纳（P1.2）；物理载体（index.md）由 P1.3 定 |
| **D4** | `FileRecord.locations_note` 辅助字段 | 契约 §3「locations 可为空但须说明不可用原因」，原字段表缺该载体 | 已采纳（P1.2） |
| **D5** | `FileRecord.source_page_id` / `source_revision` 辅助字段 | 契约 §6 `project_page` 要求「记录 source_page_id 与源 revision 作为生成元数据」，File 字段表未列 | 已采纳；与 D14 配套 |
| **D6** | 「根 Page 无别名冲突」的判定口径：`Page.aliases`（无 scope，按 Space scope 计）与同 scope `AliasRecord` 合并判唯一；重复一律报 `alias_conflict`，若该名还出现在根页自身 `aliases` 中再追加 `root_alias_conflict` | 契约该句未给判定口径 | 已采纳（P1.2）；写入面已同口径（终修轮 C2） |
| **D7** | `RevisionSequence` / `IdSource`（`UlidIdSource` 默认、`SequenceIdSource` 测试用）作为 `apply_command` 注入参数 | core 是纯函数，需要确定性修订/ID 源；真实修订与 ULID 由 Backend 提供 | 临时：P1.3 Backend 注入真实实现后参数仍在，默认源降级为测试用 |
| **D8** | `CommandRejected.code` 直接沿用 forge `ErrorCode` 词表值；命令参数非法用 `usage_error`（词表无 `invalid_argument`） | 避免 P1.6 再发明第三套错误名 | 已采纳；P1.6 只做映射不改名 |
| **D9** | 段落内软换行映射为 `HardBreak`（写回为两空格硬换行） | 契约未规定 Plain 软换行语义；HardBreak 是契约原生 inline，round-trip 可证稳定 | 已采纳；若 P1.3 要求 CommonMark 软换行（空格连接），改此法即可 |
| **D10** | 新增只读派生视图 `iter_blocks` / `block_ids` / `iter_inlines` / `link_targets` / `file_ids_in_document` / `contains_block` | 判例 1（包含与引用分离）与 P1.3/P1.5 需要；契约只点名 `children` 是派生视图，未禁止其他只读视图 | 已采纳（P1.2） |
| **D11** | `RemovePage` 语义：显式叶子删除，前置 = 非根、无子页、无附属文件、无入边关系/自环、无 alias 指向；只清理该页出边 | 契约明示「基线不含隐式递归删除」，但未定义删除语义 | 已采纳；入边判定改为端点精确解析（终修轮 C1） |
| **D12** | `build_space` 只拒绝重复 ID，不自动全量校验；校验走 `validate_space` 返回全量诊断 | 一次性报告全部问题，避免首个错误就中断 | 已采纳（P1.2） |
| **D13** | 超出任务声明子集的 `blockquote` 纳入无损子集（契约核心块、映射无损）；数学 / Raw HTML / 行内图片 / 列数不符表格 / 任务列表 / 脚注 / frontmatter / 块级数学 / setext 标题 / 缩进代码 / 引用式链接 一律进 `degradations` | 契约 BlockAST §5 要求「不能标记 plain 无损」；声明外语法必须显式降级（终修轮 C5 补齐 7 种） | 已采纳；`lossless` 语义以 degradations 非空为准 |
| **D14** | `ProjectPage` 生成的投影 File 挂在源 Page 的 `file_ids` 中，并打 `FileRecord.projected=True`（另有 D5 的 source_page_id/source_revision） | **契约张力**：Page §6 说「原 Page 不变」，而 §4 说 `file_ids` 成员由 owner 派生、File 必须有 `owner_page_id` 且被 owner 列出。投影要成为可寻址 File 就必然增加源页的附属文件清单 | 已登记并缓解（终修轮 C4 裁定）：<br>(a) `projected=True` + `source_page_id`/`source_revision` 让投影与用户附件可区分（`PutFile` 更新与 `TransferFile` 移交均承接该标记，核销轮 N1）；<br>(b) 不变量维持「唯一 owner 且被列出」，不引入无主 File；<br>(c) 「原 Page 不变」解释为**身份/归属/正文/既有成员相对次序不变，`file_ids` 末尾追加一项**（实现确为末尾追加，见 `_file_position`）——`file_ids` 与 `revision` 确实会变，故不写「结构不变」；<br>(d) P1.6 对 `projected` 做只读/可回收标记（后续批） |
| **P2-8**（登记为前置项，未改码） | 跨 Space 引用：`TargetRef` 加 space 维 | 契约 §4 要求跨 Space 引用同时携带 space_id + 对象类型 + ID；core 现状**拒绝**带 space 限定的写法（`page:` 后缀里出现 `:` 即非法） | 归 P1.7 互操作范畴，届时做设计决策；core 现状保持 |

## 终修轮裁定附注（C1–C6，2026-11-29）

这些不是新增偏离，而是把契约留白处**钉死口径**，一并留档便于后续批引用：

| 编号 | 裁定 |
|---|---|
| C1 | 删除类命令的引用保护一律「解析端点后按 ID 精确比对」；**不做前缀匹配**；端点不可解析时保守拦截。自环视为入边。 |
| C2 | alias 唯一性的**写入面与校验面共用 `invariants.alias_claims`**：`AddAlias` / `CreatePage(aliases=)` 命中占用即拒（`alias_conflict`）。 |
| C3 | `RemoveFileFromPage` = **删除文件**（成员 + FileRecord 同时移除），不留「无主悬挂」（悬挂会违反 §4 派生视图不变量）。`PromoteFile(keep_file=False)` 内部复用同一前置做删除。删除类引用保护的错误码统一为 `invalid_tree`（`RemovePage` / `RemoveFileFromPage` / `PromoteFile(keep_file=False)` 三者一致）。`ReorderPages` 一律调用 `equidistant_orders` 重编号——这是契约 Page §2「间隙不足时重编号」的公开入口。 |
| C4 | 见 D14。 |
| C5 | 7 种声明外语法各自有独立 `degradation.kind`，原文进 `detail` 保留字段；`lossless` 仅当 degradations 与 unresolved 都为空时为真。 |
| C6 | 架构闸门对相对导入按包解析成绝对名比对；`if not TYPE_CHECKING:` 不是守卫；文本黑名单覆盖 `eval`/`exec`/`compile`/`__import__`/`importlib`（用正则避免误判 `re.compile(`）。 |
