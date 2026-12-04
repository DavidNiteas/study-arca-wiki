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

---

# P1.3 · adapters/filesystem 偏离登记

> 契约基准新增：`物理映射-本地目录.md`（主契约）、`契约-Adapter.md`、`01-目标与设计.md` §2.2、
> `research/tech-deep-dive.md` §3（Windows 文件系统语义，四段式防护的实测来源）。
> 编号沿用 `P13-n`，与 core 的 `Dn` 区分。

| 编号 | 内容 | 理由 | 裁决 |
|---|---|---|---|
| **P13-1** | `load_space(root)` 返回 `LoadResult`（含 `model` / `page_paths` / `file_paths` / `violations` / `notices` / `consistency`），另给严格入口 `load_space_model(root) -> SpaceModel`（不可用即抛 `invalid_tree`） | 任务书草图写 `load_space(root) -> SpaceModel`，但 §12.1 要求逐现场报告、契约 Adapter §1 要求一致性等级与物理绑定——裸模型没有载体装这些证据。严格入口保证「要模型的人拿到的模型一定是可用的」 | 已采纳（P1.3）；`LoadResult.model is None` 专表「拒绝形成有效快照」（重复身份） |
| **P13-2** | File/独立别名统一落 `.wiki/aliases.json`（`wiki-aliases/v1`），**不写进** `manifest.json` | 契约 §8 说「Page 别名保存在 page.json；File 别名可保存在 manifest」，后者是 *may*。若同一条别名既在 `manifest.aliases` 又在 `aliases.json`，core 的 `alias_claims` 会把同一个声明者数两遍，制造假 `alias_conflict`。单一物理家更安全 | 已采纳（P1.3）；`page.json.aliases` 仍是 Page 别名的唯一家（不进 `aliases.json`） |
| **P13-3** | `relations.json` / `aliases.json` 的 schema 名自定为 `wiki-relations/v1` / `wiki-aliases/v1` | 契约 §2 只规定「登记在 `.wiki/relations.json` 的 relations 数组」，没给 schema 名 | 已采纳；读时严格比对，不在集合内报 `unsupported_schema` |
| **P13-4** | Page/File 修订 = **内容派生哈希**：Page = `page.json` + 正文权威 + manifest 的规范摘要 → `rev-<16 hex>`；File = 实际字节 sha256 前 16 位 → `rev-<16 hex>` | 契约 §9 只要求「Page 修订由 page.json、正文权威和文件 manifest 共同计算」，未规定算法；D7 说真实修订由 Backend 提供。派生化让 `load → save → load` 的修订天然稳定，且 mtime 不参与（§9「mtime 只用于缓存」） | 已采纳（P1.3）；如需单调递增序号式修订，P1.4 与 store 结合时替换 |
| **P13-5** | `save_space` 需要 File 字节（`blobs` 显式给，或从既有 `locations` 回读），缺字节即 `invalid_tree` 拒绝 | 全量物化若允许「只写 manifest 不写字节」，就会在磁盘上留下指向空气的清单——比不写更坏 | 已采纳（P1.3） |
| **P13-6** | `inspect().writable` 只声明 `save_space`（全量物化）；`logical_write_ops` 另列契约 §10 的逻辑操作作为「方向声明」 | 逐命令 apply 需要 `operation_id` / 指纹 / 恢复日志（§12.2），那是 P1.4 与 store 结合的事；提前声明会变成假能力 | 已采纳（P1.3）；P1.4 落地后把 apply 加进 `writable` |
| **P13-7** | Plain 正文的「重新解析」复用 core `convert_markdown` 做**诊断器**：`degradations` → `degraded_syntax` notice；解析出的 Link inline 用来解析本地相对链接 | 契约 §12.1 要求「超出声明的无损子集则报告，不自动丢弃语法」；core 已有这套声明与诊断，重复实现会漂移 | 已采纳（P1.3）；**不改写用户字节**（逻辑链接的规范化改写属导入动作，不在扫描期做） |
| **P13-8** | 一致性指纹**不含目录 mtime**，只用「文件 (相对路径, mtime, size)」+「目录成员清单」 | 目录 mtime 只在成员增删时才更新，而 NTFS 上这一更新是延迟/不稳定的（写入后要等句柄关闭或后续操作才落定），拿它当变更信号**信噪比很差**：信息与「文件清单 + 目录成员清单」完全冗余，却会引入时序抖动。目录成员的增减本来就被文件条目与目录清单覆盖 | 已采纳（P1.3）；P1.4 换成受管写变更计数后可再收紧 |
| **P13-9** | 既有目录名不符合 §4.1 slug 形态时只报 `slug_not_conforming`，**不自动改名**；`assign_page_paths(existing=...)` 优先保留既有目录名 | 契约 §4.1「修改 slug 时登记旧别名」隐含「改 slug 是显式动作」；扫描期改名等于替用户做决定，还会打断外部链接 | 已采纳（P1.3） |
| **P13-10** | 适配器拒绝的错误码：物理层用 tech-deep-dive §3.3.6 的 `E_*` 码（`E_PATH_ESCAPE` 等，`PathGuardError.code`）；结构错误用 `StructureError`（回执码 `invalid_tree` + 更具体的 `detail_code`） | forge 词表里没有 `E_PATH_*` 这一类细节码；两层码让 P1.6 既能映射退出码又不丢诊断 | 已采纳（P1.3）；P1.6 做映射时确认是否需要把 `E_*` 收进词表 |
| **P13-11** | `SaveResult.consistency` 用独立标签 `per-file-atomic`（`consistency.WRITE_PER_FILE_ATOMIC`），**不复用** §12.3 的 `atomic/observed/mixed` | 写入侧能证明的只是「每个文件 `os.replace` 原子 + 发布后回读校验整组后像」；整树原子切换需要卷快照，若借用 `atomic` 就是撒谎，若借用 `mixed` 又丢掉了「逐文件原子」这条真话 | 已采纳（P1.3）；读取等级词表保持三值不被污染 |
| **P13-12** | 后像校验失败时抛 `AdapterRejected("invalid_tree")`，但提示词明确写成「应冻结为 indeterminate」 | 本批没有 `operation_id` / 恢复日志（§12.2 的完整协议在 P1.4），拿不到「同号记录」；此时唯一诚实的说法是「证据不足 = indeterminate 语义」，让调用方重新 load 判定，而不是假装 committed 或 rejected | 已采纳（P1.3）；P1.4 用 operation_id 把这条落到正式回执 |
| **P13-13** | 契约 §12.1 要求的三个人工补救动作，本批**只落地「另存差异」**：Rich 页 `index.md` 与将写投影不一致时，`save_space` 把旧人工稿原字节写到同目录 `index.manual.md` 并报 `projection_drift`（不覆盖、不丢弃；该文件是**纯人工存档**，不参与任何校验、不被读回、不被 prune） | 「显式复制分配新 ID（重写复制域内引用）」和「显式接纳外部修改（同时发布字节与新清单修订）」都是**带引用重写的多对象事务**，需要 `operation_id` + 恢复日志，属 P1.4 之后 | 部分落地（P1.3 只做另存差异）；**P1.4+ backlog**：`copy_page(new_id)` / `accept_external_modification(file_id, bytes)` |
| **P13-14** | 部分发布失败时写 `.wiki/.incomplete-publish.json` 面包屑（`wiki-publish-breadcrumb/v1`：失败点 + 已发布前缀），下一次 `load_space` 见到它就报 `post_publish_mixed_state`；下一次成功 save 时清除 | 混合态一旦发生就是**物理事实**，不能靠回执措辞抹掉；但完整的恢复日志（前像/后像/同号续做）要 §12.2 全套，本批没有。面包屑只做「上次没闭合」的提示，不做恢复、不提供幂等 | 已采纳（P1.3）；P1.4 用 operation_id + 恢复日志取代 |
| **P13-15** | 新增错误码 `write_indeterminate`（`errors.WRITE_INDETERMINATE`），并给 `AdapterRejected` 加 `status`（`rejected` / `indeterminate`）与 `published` 前缀清单 | forge 词表只有 rejected 类码，没有「写未知」这一档；把部分发布硬塞进 `invalid_tree` 会让调用方误以为「没有发布」而按号重试 | 已采纳（P1.3）；P1.6 映射退出码时把 `indeterminate` 映射到「部分未知」档（退出码 2） |
| **P13-16** | 修订词表两套并存：core 的 `revision_sequence_for` 产出 `rev-<数字>`，物理层的 `load_space` 产出 `rev-<16 hex>`（内容派生） | 前者是 P1.2 的**确定性注入源**（测试可复现），后者是 P1.3 的**后端真实修订**（`load → save → load` 稳定、mtime 不参与）。两者只在「同一次写入链路内混用」时才有歧义 | 已登记；**P1.6 命令层适配时统一**（命令回执的 `expected_revision` 一律用后端派生的 `rev-<hex>`，`RevisionSequence` 降为纯测试夹具） |

## P1.3 未自动化 / 未实测项（manual-only）

| 项 | 为什么没自动化 | 现有覆盖 |
|---|---|---|
| 真实云占位（OneDrive「仅在线」条目）读取拒绝 | 本机 OneDrive 目录内无占位样本（扫 3955 条全为普通文件），造不出真占位 | F17 用合成 `stat` 覆盖判定与拒绝路径；`docs` 与 `inspect.notes` 明确标注真机占位需在用户环境验证 |
| 真正跨卷落盘写入（暂存在 C:、目标在 D:/F:） | 自动用例只做「拒绝发生在任何写入之前」的证明（`publish_staged` 的 `E_CROSS_VOLUME`），不往被测仓所在卷写测试文件 | F15 断言 `E_CROSS_VOLUME` + 目标未创建 + 暂存未消费；真跨卷写入留给手工/CI 多卷环境 |
| 8.3 短名（`PROGRA~1` 形态别名）逃逸 | 本卷未生成短名（`GetShortPathNameW` 返回原名），构造不出来 | 无自动覆盖；`inspect.notes` 登记为未实测，P1.6 `doctor` 时用 `GetShortPathNameW` 抽样 |

## P1.3 核销轮登记（N1–N9，终审后）

> N1 已在本批修完；N2–N9 是**不改代码、按裁定登记归属**的项。
> 「P1.6 裁定项」= 需要在 P1.6 命令层/诊断层做二选一或口径决定；
> 「P3」= 工艺/清理，不阻塞 P1.3 闭合。

| 编号 | 内容 | 裁定 / 归属 |
|---|---|---|
| **N1** | 投影漂移**判定口径不一致**：load 侧 decode+LF 归一+`strip` 比较（判无漂移），save 侧比原始字节（判漂移并多存一份 `index.manual.md`）。`gamma/index.md` 写成投影的 CRLF 版即可复现 | **本批已修**：新增 `layout.projection_matches(stored, document)` 作为全仓**唯一**比较口径（§12.1 意义上的「另存差异」判定），`_check_projection` 与 `_manual_projection_archives` 都调它；测试 `test_n1_crlf_only_projection_is_not_drift_on_save` / `test_n1_real_content_difference_still_reports_drift_and_archives` |
| **N4** | `prune` 遇到「被删页面目录里还有非受管条目」→ 按设计保留目录（`prune_dir_kept`），但空不掉的目录会被 `scan_page_dirs` 当成页面目录 → 下次 load 报 `missing_page_meta` → 树不可用 | **P1.6 裁定项**：届时在「升级为 error 诊断（明确告诉用户删什么）」与「拒绝 prune 并返回原因」之间二选一。当前行为是「保留用户文件优先，宁可树报不可用」 |
| **N8** | 严格入口 `load_space_model` 会放行 `post_publish_mixed_state`（它只看 `model` 与 error 级诊断，面包屑是 notice）→ 混合态下仍能拿到「可用模型」 | **P1.6 裁定项**：届时在「严格入口遇面包屑即拒（`invalid_tree` + 提示核对）」与「显式 `allow_mixed=True` 才放行」之间二选一。当前语义：面包屑只提示，不改变可用性判定（与 §12.3「不得靠一致性等级洗掉」不冲突，但严格入口是否该更严由 P1.6 定） |
| **N5** | 页目录下的普通子目录（用户自己建的 `drafts/` 之类）被 `scan_page_dirs` 当作页面目录 → `missing_page_meta` 结构错误 | **经理定调：契约字面语义保留**（契约 §2「每个页面目录必须包含 page.json」+「除根 Page 外每个 Page 恰有一个物理父 Page」不区分「用户目录」），**P1.6 在诊断层文档化**：`missing_page_meta` 的提示须写明「若这是你自己的普通目录，请移出 Space 或给它加 page.json」 |
| **N2** | `_publish_all` 里 `os.makedirs` 失败分支抛 `rejected`（未带已发布前缀）——若此前已有条目发布成功，语义应与发布失败一致（indeterminate） | **P3 记录项（backlog）**：本批 `makedirs` 失败只可能发生在第一个条目（父目录 `_ensure_root` 已建），实际不可达；P1.6/P1.4 统一回执语义时一并处理 |
| **N3** | 常量分散：`BREADCRUMB_NAME`/`BREADCRUMB_SCHEMA` 在 `backend.py`，`MANUAL_ARCHIVE_NAME` 在 `layout.py`，`WRITE_INDETERMINATE` 在 `errors.py` | **P3 记录项**：命名空间理一遍（物理文件名归 layout、回执码归 errors）后集中导出 |
| **N6** | `adapters/filesystem/__init__.py` 的 `__all__` 未导出核销轮新增符号（`WRITE_INDETERMINATE`/`STATUS_INDETERMINATE`/`projection_matches`/`BREADCRUMB_*`） | **P3 记录项**：等 N3 定完命名空间后一次性补齐导出，避免现在补了又改 |
| **N7** | 「前层校验」缺少专门测试钉住（例如 `assign_page_paths` 对 `existing` 的非法路径、`render_space` 对 `locations` 逃逸的拒绝目前靠上层用例间接覆盖） | **P3 记录项**：给 `_safe_parts`/`_assert_safe_relative`/`_file_relative_name` 各补一条直接单测（现有 D1 组已覆盖端到端行为，不是空缺） |
| **N9** | 文档两处待补句：① `SaveResult.consistency` 的 `per-file-atomic` 未说明「后像校验失败时该标签不成立」；② `inspect().notes` 未提「`readable_planned` 里的名字在 P1.6 前无入口」 | **P3 记录项**：并入 P1.6 文档轮一起写，避免现在就与 P1.6 措辞打架 |

---

# P1.4 · store 链基座偏离登记

> 契约基准新增：`01-目标与设计.md` §2.4/§2.5（三级体系 / 快照=联合凭证 / 压缩=追加登记 /
> GC 四类根 / 显式版本法）+ §4 判断 1 + `02-施工路线图.md` P1.4 行 +
> `research/tech-deep-dive.md` §3（Windows 文件系统语义）+ `docs/store-crash-semantics.md`（本批新增）。
> 编号沿用 `P14-n`，与 core 的 `Dn`、P1.3 的 `P13-n` 区分。

| 编号 | 内容 | 理由 | 裁决 |
|---|---|---|---|
| **P14-1** | **结构调整**：`src/arca_wiki/adapters/filesystem/paths.py` 提升为 `src/arca_wiki/fsops.py`（顶层共享内核）；adapters 的 3 个源文件、3 个测试、1 个夹具与包导出一并改引用；`adapters/filesystem/paths.py` 删除 | **二选一裁定**：任务书允许 `arca_wiki/fsops.py` 或 `store/_fsops.py`。选**顶层**——`store` 不 import `adapters` 与 `adapters` 不 import `store` 同时是铁律，若放 `store/` 下，adapters 就必须反向 import store。依赖方向变成 `core ← fsops ← {adapters, store}`，两侧都能用且都不越界（`test_store_architecture.py::test_fsops_is_below_both_adapters_and_store`） | 已采纳（P1.4） |
| **P14-2** | 账本行编码**钉死**：JSON 键排序 + 紧凑分隔（`(",",":")`）+ `ensure_ascii=False` + UTF-8 + `\n`；未知字段、缺字段一律拒绝（严格读）；`seq` 从 1 连续；`compress.folds` 编码为 `{"from_seq","to_seq"}`；`pin.target` 编码为 `{"kind","id"}` | 行字节本身是审计对象（`compress.audit_hashes` = 原行 sha256），任何编码自由度都会让审计哈希不可复现。契约只给 `folds:[A..B]` 的语义，未给 JSON 载体 | 已采纳（P1.4）；P1.5 若需字段扩展须先改这里并重发审计口径 |
| **P14-3** | `recovery_payload` 形状由 store 钉死为 `{snapshot_document: <sha256>, objects: [<sha256>…]}` | 快照文档的语义投影归 P1.5，但 store 必须知道「这一行引用了池子里哪些对象」，否则 GC 无从算根。01 §2.5 只写字段名，未给内部形状 | 已采纳；P1.5 只要遵守该形状即可无缝接入 |
| **P14-4** | 账本读的返回值是 `LedgerRead(records, lines, issues, trailing_partial_bytes, file_size)`，不是裸记录列表 | 审计哈希需要**原始行字节**；半行容错需要「有效前缀」的长度。裸记录列表装不下这两样 | 已采纳 |
| **P14-5** | 追加前**截掉从未生效的半行尾段**（`truncate` 到 `effective_bytes`） | 不截就会把新行拼到半行后面 → 半行 + 新行一起变坏，丢掉一次有效追加。截掉的是从未生效的字节，不是历史（见 `store-crash-semantics.md` §3） | 已采纳；账本「永不重写」的解释据此收窄为「**有效记录**永不重写」 |
| **P14-6** | 追加后**回读确认**该行生效，否则抛 `ledger_write_failed` | 崩溃语义要「完整或缺失」，写入面就必须给出可判定的回执，而不是「写进 OS 缓存就算成功」 | 已采纳；O(n) 回读，单写者 + 显式版本法下可接受 |
| **P14-7** | `append_compress` 的 `audit_hashes` = 被折叠各**原始行**的 sha256；`chain_view` 校验失败时**不采信**该压缩（区间保持活跃） | 凭证失效时宁可多保护（对象留池）也不能误删；压缩是「登记」不是「删除」，失效就退化成未压缩 | 已采纳（P1.4） |
| **P14-8** | GC 根 ④「压缩终态」口径钉死为：**所有** `compress` 记录的 `folded_into` 快照（含已被后续压缩折叠的老终态） | 01 §2.4 只写「压缩终态」未说是否含历史终态。不含则「老终态」无根可依，且四类根无法做到「每类独立可测」；含它则区间等价性的审计锚点永远可恢复（`test_gc.py` 的场景图） | 已采纳；如改口径须同步 01 §2.4 + `test_gc.py` |
| **P14-9** | GC 计划 = `GcPlan`（orphans/`last_referenced_seq`/`roots_by_kind`/residue/missing/problems），`plan_hash = sha256(canonical_json(plan))`；canonical 用 store 内部最小规范化（键排序 + 紧凑 + 禁浮点） | P1.5 才落 rfc8785（JCS）。计划里刻意不出现浮点，而两套规范化对「字符串/整数/布尔/null/数组/对象」输出完全一致，所以 P1.5 换实现不破已发出的 plan-hash | 已采纳；`gc.canonical_json` 写明该等价性 |
| **P14-10** | 新增诊断「被引用但池中缺失」：`GcPlan.missing` + `problems: missing_object:<sha256>` | 证据链断口必须可见——否则「对象被外部删了」会被误报成「没有孤儿，一切正常」。GC 不修不删，只报 | 已采纳 |
| **P14-11** | `.wiki/objects/.staging/*` 与 `.wiki/.stage-*`（pins/ledger 原子替换暂存）以及其它非规整条目计入 `inventory().residue`，**只报告不自动删**；GC apply 只搬对象 | 崩溃残留要可见；但 GC 只对对象域，顺手清别人的文件会破坏「GC 只回收孤儿对象」这条边界。**承诺边界**：residue 只保证「报告可见」，**不保证**「一定会被清理」（清理入口归 P1.6/P1.8） | 已采纳；返修轮按 D-5 收窄措辞并扩扫描范围 |
| **P14-12** | trash 目录名用 **UTC 日期**；30 天保留期只提供 `expired_dates()` 计算，`purge` 必须显式调用 | 与 federation pin 的 `verified_at` 时区口径（UTC）一致，跨机器建 trash 不会隔天对不上；「不自动清 trash」是 01 §2.4 显式版本法的一部分 | 已采纳 |
| **P14-13** | `CasStore.get(digest, verify=True)` **默认校验**；`verify=False` 是显式逃生口。`put(data, verify_existing=False)` 默认幂等 no-op、`verify_existing=True` 时损坏则覆盖（**显式自愈**）。新增 `put_stream`（1 MiB+ 流式，接口扩展）与 `digest_stream` | CAS 的立身之本是「读到的一定是那个摘要的字节」；大对象取证/性能场景需要能显式关掉重算。自愈必须显式：`put` 在热路径上逐个重算等于把 CAS 变成全量校验器，且会掩盖「同一摘要两次不同字节」的真实故障。02 只要求 `put/get/verify`，流式是 01 §2.5「大对象不整块进内存」的落地 | 已采纳 |
| **P14-14** | 新增 `MemoryCas` / `MemoryLedger` / `MemoryTrash`（接口参考实现，非测试替身）与 `FilesystemStore.rebuild_index() -> DerivedIndex`；**不落** SQLite 派生索引 | 02 P1.4 允许索引降级为可选。把「索引可重建」做成 `DerivedIndex.digest()` 可断言性质（同样三件套 → 同一指纹），P1.9 再换 SQLite 且复用同一组契约用例 | 已采纳（降级实现） |
| **P14-15** | wiki 仓根 `.gitignore` 增 `.wiki/objects/`、`.wiki/trash/`、`.wiki/.stage-*`；`ledger.jsonl` / `pins.json` **不**忽略 | 01 §2.4 三级体系：文本域进 git（账本/pins），字节域不进（对象/trash），暂存文件两边都不该进。写成测试防漂移（含 `git check-ignore` 实检） | 已采纳；测试 `test_store_fs.py::test_gitignore_*` |
| **P14-16** | 错误码双层：CAS（`object_missing`/`object_corrupt`/`object_unreadable`/`object_write_failed`）、账本（`ledger_half_line`/`ledger_invalid_json`/`ledger_compress_audit_mismatch`/`ledger_parent_mismatch`…）、pins（`pin_conflict`/`pin_not_found`/`pins_invalid`）、GC（`gc_plan_stale`/`gc_apply_incomplete`） | 沿用 P13-10 的双层码做法：域内细节码 + P1.6 映射 forge 词表；P1.6 冻结词表时再决定是否收编 | 已采纳；P1.6 映射项 |
| **P14-17** | 账本读侧容忍 CRLF（`json` 容忍尾随空白），**写侧只写 LF** | 用户可能用编辑器动过文本域文件（文本域进 git，手工编辑是允许的）；但本库自己生成的字节必须 `\r` 计数为 0（P13 教训） | 已采纳 |
| **P14-18** | `snap_id` 形态 `^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$`；`label`/`trigger`/`reason` ≤200 字符；`semantic_hash` 与所有摘要必须是 64 位小写 hex | 与 core 的 ID 双档校验（D2）同精神：不透明但**可安全落文本行**（禁路径分隔符/控制字符）。写侧同口径校验，防止「写进去后读不回来」= 静默丢快照 | 已采纳 |
| **P14-19** | 单写者：并发写不声明安全；`O_APPEND` 与「同内容幂等」只在单写者前提成立 | 01 §4 判断 1 已把边界收窄为「单机、单写者，协作走互操作层」；这里只是把它落到 store 的文档与 note 上 | 已采纳 |

## P1.4 返修轮（初审 D-1..D-15）

> 初审有条件通过（0×P1 / 5×P2）。下表是**每条的落码判据**，与上一节的 P14-n 互为补充：
> P14-n 记「设计口径」，本表记「返修后的事实」。

| 编号 | 判据（返修后的事实） | 落点 |
|---|---|---|
| **D-1** | **活跃序列恒按 seq 升序**；非对齐压缩（把早期区间折叠进更晚快照）不再把终态插到前面；冲突报 `ledger_active_order_anomaly`（error，挂在压缩行上，每次读重现同一条描述），随后按 seq 重排。**head = 末条活跃快照**（见 D-15） | `ledger.py::chain_view`、`ChainView.head`；测试 3 条 |
| **D-2** | `apply(plan_hash)` 两道闸：①哈希绑定（`gc_plan_stale`）；②**计划有诊断即停手**（`gc_plan_problems`），`allow_problems=True` 才放行 | `gc.py::GcScanner.apply`、`PlanProblems`；测试 2 条 |
| **D-3** | 尾段**性质判别**：完整 JSON 缺换行 → `ledger_uncommitted_line`（warning）+ **拒绝追加、字节不动**；残字节才按半行截掉 | `ledger.py::_tail_issue`、`fs_impl.py::FilesystemLedger._repair_tail`；测试 2 条 |
| **D-4** | `recovery_payload` 键集**精确** `{snapshot_document, objects}`；缺 `objects` 即拒（不再默认空数组） | `ledger.py::parse_record`；测试 1 条 |
| **D-5** | (a) 文档收窄：暂存残留承诺只覆盖「报告可见」，不覆盖「必被清理」；(b) `inventory()` 扫描范围扩到 `objects/.staging/*` **与** `.wiki/.stage-*` | `store-crash-semantics.md` N3、`fs_impl.py::inventory`；测试 1 条 |
| **D-6** | 删除 `ChainView.active_digests()`（死代码）；闸门从「结构断言」升级为**防漂移扫描**：`recovery_payload.digests()` 除 `gc.py` 外禁用（`references()` 改为直接展开字段） | `ledger.py`、`test_store_architecture.py` |
| **D-7** | `test_ledger.py` 全部参数化 `["memory","fs"]`（48 → 95 条）；两实现共用 `build_snapshot_record` / `build_compress_record` / `build_pin_event_record` / `next_seq`，**写侧校验只有一份** | `ledger.py`（共享 builder）、`fs_impl.py`、`test_ledger.py` |
| **D-11** | `LedgerIssue.severity` 两档：warning（半行/未提交/编码/坏 JSON/坏记录/seq 重复/跳号/压缩无效果）与 error（chain_broken/重复快照/压缩区间/审计不符/顺序异常）；**未登记 code 一律 error**（fail-closed）。`to_violation()` 用该 severity | `ledger.py::_WARNING_ISSUES`/`_ERROR_ISSUES`；测试 1 条 |
| **D-15** | **head 语义精化**（见下） | `ledger.py`、`01 §2.4` 括注、本表 |

### D-15 · head = 末条活跃快照（非字面末行）

01 §2.4/§2.5「head = 账本末行」在压缩存在时**必须精化**：

- 字面末行可能是 `compress` 记录（压缩本身追加一行）或 `pin` 轨迹行；
- 非对齐压缩下，字面末条**快照**行也可能已被折叠（例如把 [1..2] 折叠进 s6 后继续追加 s7，
  账本上最后几条快照是 s5、s6、s7，但活跃链是 s3..s6 后再 s7——head 该取活跃链上 seq 最大的那条）。

裁定：**head = 活跃链上 seq 最大的快照行**；`ChainView.head` 与 `Ledger.head()` 均如此。
01 §2.4 已同步加括注（括注明确「压缩终态 = 所有 folded_into（含老终态）；head = 末条活跃快照」），
防止后人把 D-1 的排序修正当 bug 改回去。

### P14-20 · core.errors 增 `SEVERITY_WARNING`

D-11 需要 warning 档，而 core 原先把 severity 域钉死为 `error|unresolved`。新增 `SEVERITY_WARNING`
并纳入 `SEVERITIES`；`errors()` 仍只取 error，所以既有写侧阻断语义不变；新增 `warnings()` 取该档。
`adapters/filesystem/errors.py` 的「取值域」注释同步放宽。理由：warning 是**跨层**需要的第三档
（store 的坏行/跳号、未来适配器的降级提示），藏在 store 里造私有词表会让 P1.6 又要映射一次。

## P1.4 随批登记（不改码，归 backlog）

| 项 | 内容 | 归属 |
|---|---|---|
| **P3-16**（P1.3 遗留） | manifest 每页读 3 次 / stamp 全树扫两次——性能优化不是 P1.4 范围，本批**不动** | 保留在 P3 backlog |
| `git_commit` 捷径字段 | 01 §2.5 的「FS 后端额外记 `git_commit` 作恢复捷径」**未在 P1.4 落**：它是快照动作的 FS 特化（P1.5 生成器/P1.6 命令层）。账本当前是严格读（未知字段即拒，P14-2），届时加字段须同步改读侧并在 P14-2 补一行 | P1.5 / P1.6 |
| 暂存残留清理 | `.staging/*` 与 `.wiki/.stage-*` 目前只报告不清理（P14-11）；需要一个显式入口（`doctor` 或 `aw store clean`） | P1.6 / P1.8 |
| trash 自动清理入口 | `expired_dates()` 只算日期，何时 `purge` 由调用方决定；`sa gc` 命令面在 P1.6 | P1.6 |
| `Ledger.view()` 每次全量解析 | 单写者 + 显式动作下可接受；若 `sa log` 需要大账本，P1.9 用 SQLite 索引或增量游标 | P1.9 |
| `FilesystemPins` 的 `added_by` | 01 §2.4 未要求操作者字段；审计字段统一在 P1.6 命令面加（会改 `wiki-pins/v1`，须同步 schema） | P1.6 |

---

# P1.5 · snapshot（语义投影 / JCS / 快照文档 / 三维对账）偏离登记

> 契约基准新增：`契约-Snapshot.md`（主契约：§1 结构/§3 规范化与哈希/§4 对账结果/§7 判例）、
> `契约-BlockAST.md` §1/§5/§6、`01-目标与设计.md` §2.4/§2.5、`research/tech-deep-dive.md` §1（JCS 选型与实测）。
> 编号沿用 `P15-n`，与 core 的 `Dn`、P1.3 的 `P13-n`、P1.4 的 `P14-n` 区分。

| 编号 | 内容 | 理由 | 裁决 |
|---|---|---|---|
| **P15-1** | `arca-wiki/snapshot/v1` 信封**不内嵌** `recovery_payload` 字段；载荷由 `SnapshotDocument.payload()` 给出（`{snapshot_document, objects}`），`as_view()` 提供带该字段的便利视图但不落盘 | P14-3 的 `snapshot_document` = 「信封在 CAS 里的摘要」；写回信封内部即**自指**（先算摘要才能写字段，写字段又改变摘要）。不内嵌后摘要恒等于**读到字节**的哈希，任何人可复核 | **经理裁 A**（2026-11-29）；`test_snapshot_document.py::test_envelope_has_exact_contract_field_set_and_no_recovery_payload` |
| **P15-2** | `tree_hash` 输入键集**精确**为 `{space_id,root_page_id,pages,files,relations,aliases}`，多一个键即报 `canonical_semantics_shape` | 契约 §3 只列这六键；`consistency`/`coverage` 混进来会让「同一语义、不同观测证据」算出不同哈希（契约 §1「consistency 不是语义内容」） | 已采纳；`test_canonical.py::test_tree_hash_requires_exact_contract_keys` |
| **P15-3** | `coverage` 默认 `{"requested":["shelf","content_files","metadata"],"unobserved":[]}`；`consistency` 默认 `{"kind":"mixed","source_revisions":{},"registry_revision":0}` | 本批不采集 `source_revisions`，`mixed` 是开放目录下最诚实的默认（契约 §2）。调用方可显式传 `atomic`/`observed`（纯内存模型应当传 `atomic`） | 已采纳；`unobserved` 机制在 P1.7 互操作才填 |
| **P15-4** | `wiki-diff/v1` **新增 `metadata_diff` 字段**；其余六列表保持契约语义；每个差异条目带 `dimension` 标签 | 契约 §4 的六个列表没有 metadata 的归属位，而 §7 要求「分开给出书架/内容文件/承诺元信息三项结论」。把标题/别名/Profile 塞进 `structure_diff` 或 `content_diff` 会让列表名与内容不符 | **已由 P15-13 升格为契约修订**（返修轮按 P2-5 裁定方案一改归档契约 §4） |
| **P15-5** | 规范化与哈希放 `src/arca_wiki/snapshot/canonical.py`，**不放** `core/`（tech-deep-dive §1.3 的建议位置） | core 的依赖白名单只允许纯 stdlib（`test_architecture.py`），`rfc8785` 是第三方依赖；放进 core 要么改闸门要么把包装层拆两半。snapshot 只依赖 core，方向仍是单向 | 已采纳；`test_snapshot_architecture.py` 钉死「store/adapters 不得 import snapshot」 |
| **P15-6** | 快照只保存 Plain 页的**派生 AST**；`model_from_semantics` 还原时以 `rich-block/v1` 承载同一 AST | 契约 BlockAST §5 明文「Snapshot 使用派生 AST」，正文 markdown 不在语义投影内。还原成 plain 需要「反推 markdown 再重新解析」，会把有损投影当权威。能力升级（rich）是**可见**的：`diff` 报 `content_profile_changed` | 已采纳；恢复链的恒等证明用全 rich 起点（`test_snapshot_store_integration.py`） |
| **P15-7** | 文档 page 条目保存**字面 `order`**（诊断），进哈希前换成组内**排名** `order_rank`（同 parent 下按 `(order,page_id)`） | 契约 §1 要求 page 条目含 `order`，§7 要求「语义哈希用同级相对次序，原排序键另作诊断」 | 已采纳；判例第 4 行两条测试钉死 |
| **P15-8** | 别名在语义层**合表**：`AliasRecord` 与 `page.json.aliases` 合成 `{scope,alias,target}` 一张表（page 别名 scope = `space_id`），三元组相同去重 | P13-2 把两类别名分置两个物理家；语义层若照抄物理分家，「同一旧名解析」会被算成不同语义，判例第 5 行就会漏判 | 已采纳 |
| **P15-9** | `recovery_payload.objects` = File `sha256` 按文件顺序**保序去重** | P14-3 只说「文档内 blob_manifest 涉及的对象摘要（保序）」，未规定序与去重责任；按文档顺序取最可复现 | 已采纳；写入方仍可再 `put`（幂等） |
| **P15-10** | `diff` 报告**不序列化** `consistency` 两侧取值；只在「不是 atomic/observed」时进 `consistency_warnings`（`consistency_not_lossless` / `consistency_missing`） | 契约 §1 要求「跨宿主必须分别报告」，但 §4 的输出字段表没有它的位置。本批先在进程内 `DiffResult.consistency` 给出，序列化形状留 P1.7 与互操作报告一起定 | 待 P1.7 定形（届时可能升为正式字段） |
| **P15-11** | **本批已落仓 6 组官方向量 + 40 万浮点互验**（初审补证后转正）：`tests/fixtures/rfc8785/{input,output}/` 逐字节复制自上游 sdist（Apache-2.0，附 README 溯源），`test_t1` 双实现逐组断言；`test_t2` 嵌入 Appendix B 的 26 条 IEEE 754 位型；`test_t3` 嵌入 RFC §3.2.3 属性排序样本；`test_x5` 抽样从 **1 万**（P1.5 初版体量）扩到 **40 万浮点**（30 万随机位型 + 10 万十进制风格），`test_x5b` 的键字母表补 **PUA（U+E000–U+FFFF）** 覆盖 UTF-16 键序缺口 | 初版误称「官方向量不可得」——实际 `rfc8785` 的 **sdist** 带 `test/assets/`（wheel 不带），用 `pip download --no-binary :all:` 即可取回；体量不足是欠账而非限制 | 已采纳并返修；取证路径见 `tests/fixtures/rfc8785/README.md` |
| **P15-12** | Native Extension「已声明损失」的判定口径：两侧 `degradations` 都有 `kind` 以 `native_extension` 开头、且 **`object_id` 精确等于**该页 id（或结构化字段 `pages: [page_id, …]` 命中）的条目。**不做 `detail` 子串匹配** | 契约 §4「必须在 `expected_degradations` 中逐项声明」未给判定式；子串兜底会把 `page_a1` 的声明顶给 `page_a`，把未声明的损失洗成已声明（初审 P2-2） | 已采纳；`test_snapshot_diff.py::test_page_a1_declaration_does_not_cover_page_a` |
| **P15-13** | **修订归档契约 §4**（`_dev/archive/wiki-foundation/source/_dev/wiki-foundation/契约-Snapshot.md`）：`wiki-diff/v1` 结构补 `metadata_diff` 字段 + 字段归属表（维度 ↔ 列表 ↔ `dimension` 标签） | 契约 §4 只有六个列表、无承诺元信息差异的归属位，与 §7「分开给出三项结论」冲突。原由 P15-4 以「本工单新增字段」登记，返修轮按治理「取代关系」升格为**契约修订**（本工单修订归档契约，非静默偏离） | 已采纳（P2-5 裁定方案一）；报告字段集由 `test_report_field_set_matches_revised_contract_section_4` 直接解析契约文件核对 |
| **P15-14** | `FileRecord.projected` **不进语义投影**（快照不携带 provenance）；还原产物 `projected` 一律 `False`，回收判定不得从快照继承 | 契约 File 字段表无此字段（它是 D5/D14 的生成元数据）；fail-safe 方向：导入方一律按用户附件对待只会多保不会误删。快照带 provenance 反而会把「派生/可回收」当语义，跨宿主无意义 | 已采纳（P2-6）；`test_projected_flag_flip_does_not_change_semantic_hash` 双向钉死 |
| **P15-15** | `wiki-snapshot/v2` 新增 `extensions` 字段：Native Extension 从 Portable Core **剥出**后单列 `{page_id, path, block_id, extension_type, native_version, payload, extension_hash}`；`payload` 以 **JCS 文本**承载（不是映射）；`extension_hash = SHA256(JCS({extension_type, native_version, payload}))`；`path` 是块位置 JSON-pointer；`block_id` 是**受承诺的 Rich 块锚点**（Plain 恒 `null`），`diff` 的比较键为 `(path, block_id, extension_hash)`。`extensions` **不进** `tree_hash` | 契约 §3「Native Extension 单独形成 extension_hash，不能悄悄混入 Portable Core 后失去边界」。剥离后 `tree_hash` 只覆盖 Portable Core；扩展保真与比较由 `extensions` 承担（**含块锚点**——不存 id 会让 `block:<page>:<id>` 引用往返即断，二次返修 R1 回归）。payload 转文本是为了同时满足「语义投影禁浮点」与「宿主 payload 可能含浮点」 | 已采纳（P2-1 方案 a，二次返修 R1 补 `block_id`）；`test_snapshot_document.py::test_extension_*` / `test_extension_block_anchor_survives_snapshot_roundtrip`、`test_snapshot_diff.py::test_declared_extension_change_*` |
| **P15-16** | `diff` 的 `content_profile_changed` 中 **plain→rich** 方向归入 `expected_degradations`（不算元信息差异、不阻断等价）；rich→plain 仍报差异。契约 §5 往返的证明范围据此收窄：profile 不变的空间必须 equivalent，plain→rich 升级空间在预期声明下 equivalent | 快照只保存 Plain 的派生 AST（BlockAST §5），还原必然以 rich 承载同一 AST——这是**信息不丢的能力升级**，把它当等价阻碍等于宣称「§5 往返永远做不到」。反方向（rich→plain 丢锚点能力）必须保留差异 | 已采纳（P2-4）；`test_snapshot_judgments.py::test_section5_roundtrip_of_plain_space_is_equivalent_as_expected_upgrade`、`test_snapshot_diff.py::test_content_profile_change_rich_to_plain_is_still_a_difference` |
| **P15-17** | `snapshot_document` / `snapshot_semantics` 前置调用 `core.space.invariants.validate_space`：**error 级** Violation → 抛 `SnapshotError(code="invalid_tree")`；**unresolved 级** → 并入 `semantics.unresolved`（`{object_id, code, detail}`） | 对一棵自相矛盾的树签发「无损凭证」是假证据：悬空 parent / dangling file_ids / order 冲突都会让 `tree_hash` 算出一个「看起来正常」的值。契约 Adapter §2 同时要求「不可读不等于不存在」，所以引用悬空不拒收、只登记 | 已采纳（P2-3）；`test_invalid_space_is_rejected_before_snapshot`（3 params）+ `test_unresolved_only_space_exports_and_records_unresolved` |
| **P15-18** | `order_ranks` 是排名唯一实现（含 `diff`），并**校验** `order` 必须为六位非负整数字符串（整数/None/短串一律 `snapshot_semantics_shape`）；`diff` 增加 `spec_version` 比对（不一致 → `spec_version_mismatch` + `unproven`） | 初版对 `order` 用 `str(...)` 直接排序：外来文档写 `9`/`10` 会排出 `"10" < "9"` 的反向次序，`None` 会与 `""` 合并（fail-open）。`spec_version` 不同意味着字段语义不可对齐，按字段硬比是伪结论 | 已采纳（P3-1 / P3-2 / P3-6）；`test_order_ranks_rejects_non_six_digit_order`（5 params）、`test_spec_version_mismatch_is_unproven` |
| **P15-19** | **修订归档契约 §1**（同一文件 `契约-Snapshot.md`）：`wiki-snapshot/v2` 结构补 `"extensions": []` + 条目字段与「不进 `tree_hash`、不得静默丢弃」的说明 | 契约 §3 只写「Native Extension 单独形成 extension_hash」，§1 结构里**没有承载位置**——实现不得不自创字段。按 P15-13 先例升格为契约修订（本工单修订归档契约 §1） | 已采纳（P3-b）；`test_snapshot_structure_matches_revised_contract_section_1` 直接解析契约核对 |
| **P15-19b** | **再修订归档契约 §4**：`wiki-diff/v1` 增补 `expected_degradations`（与 `unexpected_degradations` 成对）；语义 = 双方已逐项声明的预期损失，**必须可见但不阻断等价**，不改任何维度结论 | 原 §4 正文写了「必须在 expected_degradations 中逐项声明」，输出结构里却没有该字段——plain→rich 往返出现 `equivalent=true` 且两哈希不同、报告却无解释（复审 P3-c 正是这一落空）。本实现原以进程内属性承载，二次返修升为正式字段 | 已采纳（P3-c）；`test_report_field_set_matches_revised_contract_section_4`、`test_expected_degradations_is_serialized_and_explains_upgrade` |
| **P15-20** | `semantics.unresolved` 两种形状统一带 `kind`：`{"kind":"derived_reference", page_id, reference}`（Plain 派生解析未解析引用，BlockAST §7）与 `{"kind":"structural", object_id, code, detail}`（`validate_space` 的 unresolved 级 Violation）。同时给 Plain 派生解析接上**绑定判定器**（只判 `page:`/`file:`/`block:` 核心引用是否在本 Space 可解析，外部地址不参与）。调用方自带的 unresolved 原样透传（应自带 `kind`） | 两种来源形状不同、键名不同（`page_id` vs `object_id`），消费方此前只能靠猜字段判断来源；且不给 resolver 时 `derived_reference` 永不出现，等于形式主义字段 | 已采纳（P3-g）；`test_unresolved_entries_carry_kind_for_both_shapes`、`test_derived_reference_resolver_only_flags_core_references` |
| **P15-21** | 二次返修 R2（外来文档 fail-closed）：`extensions[].path` 必须是 JSON-pointer（`/` 开头）、只能落在**块数组**（`blocks` / `children` / `items`）、每段越界/缺键/类型不符即 `SnapshotError`；`payload` 文本用 `loads_checked(..., allow_float=True)` 严格读（拒 `NaN`/`Infinity`/重复键/越界整数）；`extensions[].page_id` 必须指向存在的页 | 初版还原侧 `target.insert(99, …)` 会**静默 append**（越界改变块序），`json.loads` 把 `NaN` 读成 `float('nan')`（JSON 规范外的值）。外来文档是敌意输入面，宽松读取等于替对方决定语义 | 已采纳（R2）；`test_extension_path_out_of_range_is_rejected`、`test_extension_path_must_point_into_an_existing_block_list`（4 params）、`test_nan_payload_text_is_rejected`、`test_infinity_payload_text_is_rejected`、`test_extension_for_unknown_page_is_rejected` |

## P1.5 随批登记（不改码，归 backlog）

| 项 | 内容 | 归属 |
|---|---|---|
| `git_commit` 捷径字段 | 01 §2.5 的「FS 后端额外记 `git_commit`」仍未落：它是快照**动作**的 FS 特化（P1.6 生成器顺手记 git commit），且账本是严格读（P14-2），加字段须同步改读侧 | P1.6 |
| `consistency.source_revisions` | 本批恒 `{}`；适配器侧有 `TreeStamp` 指纹但没有「覆盖窗口内全部对象的单调修订标记」（契约 §2 对 `observed` 的要求） | P1.6 / P1.7 |
| `gc.canonical_json` 换 JCS | P14-9 已注明等价且 `test_canonical.py` 复核；真正替换要等 store 与 snapshot 的依赖方向定案（当前 store 不得 import snapshot） | P1.9 |
| `restore` 物理物化 | `model_from_semantics` 只重建语义；物化到工作树（git checkout + CAS 物化）是 P1.6 命令面 | P1.6 |
| 初审 P3 余项（3 / 4 / 5 / 7 / 8 / 9） | 本批**未处置**（经理裁定「其余 P3 登记 backlog」）：按初审报告原文保留，随 P1.6 诊断/命令面与 P1.7 互操作批处理 | P1.6 / P1.7 |
| 复审 P3 余项（d / h） | 二次返修复审留项：按复审报告原文保留（本批只处置了 P3-a/b/c/e/g 与 R1/R2） | P1.6 / P1.7 |

## P1.5 二次返修说明（R1–R3）

- **R1（P2 回归，必修）**：扩展块 `block_id` 未随 `extensions` 保存 → 受承诺的 Rich 锚点往返丢失
  （还原后 id 为 `None`、指向 `block:page_a:b_ext` 的 relation 变 `unresolved_block_anchor`、
  往返 diff 从 `equal` 退化 `unproven`）。已按复审最小修：`EXTENSION_ENTRY_KEYS` 增 `block_id`、
  `_split_extensions` 记录 `item.get("id")`、`_as_block_dict` 回填；比较键同步为
  `(path, block_id, extension_hash)`。**先红后绿**记录见交付报告。
- **R2（P3-a）**：外来文档 `extensions` fail-closed（路径/页/严格 payload 读）——登记 P15-21。
- **R3（文档与口径）**：P15-15 补 `block_id`；P15-19/19b 修订归档契约 §1/§4；P15-20 统一
  `unresolved.kind`；`tests/fixtures/rfc8785/LICENSE` 放 Apache-2.0 全文；本批**零断言删除**——
  二次返修共 4 处测试**改名**（断言全部保留并在新名下加强）：
  `test_page_alias_and_alias_record_dedupe_identical_triples` → `…are_merged_into_one_table`、
  `test_content_profile_change_is_metadata_difference` → `…_plain_to_rich_is_expected_upgrade`（另加 rich→plain 反例）、
  `test_declared_native_extension_difference_is_not_unexpected` → `…_keeps_diff_equal_and_semantic_hash_identical`、
  `test_x5_oracle_agreement_on_random_structures_and_float_boundaries` → `test_x5_oracle_agreement_on_400k_floats` + `test_x5b_…_with_pua_keys`。

---

# P1.6 · CLI 命令面 + 前置遗留清偿 偏离登记

> 契约基准新增：`01-目标与设计.md` §2.4/§2.5/§2.6（显式版本法 / 快照原语 / L2 双层握手）、
> `02-施工路线图.md` P1.6 行、forge `typer_ext.py`/`protocol.py`（回执与退出码惯法）。
> 编号沿用 `P16-n`。

## 前置遗留清偿（七项，全部按经理裁定落地）

| # | 项 | 裁定与实现 | 落点 / 测试 |
|---|---|---|---|
| 1 | P1.4 anomaly severity | `ledger_active_order_anomaly` 从 `_ERROR_ISSUES` 移入 `_WARNING_ISSUES`：**非对齐压缩是合法历史形态**，顺序异常只是「活跃序列按 seq 重排」的描述，不是链条损坏 | `ledger.py`；`test_ledger.py::test_issue_severity_mapping_*`、`test_compress_non_aligned_range_*` |
| 2 | P1.3-N4 prune 保留目录 | **保持保留（用户文件优先），诊断升级**：`prune_dir_kept` 从 `Notice` 改为 `SaveResult.violations` 里的 **error 级 `Violation`**，消息写明「含非受管条目、已保留、下游会 missing_page_meta、确认是垃圾请手工删除」 | `backend.py::_prune_empty_dirs`、`errors.py::SaveResult.violations`；`test_backend.py::test_n4_prune_dir_with_untracked_entries_is_kept_as_error_diagnosis` |
| 3 | P1.3-N8 严格入口 | `load_space_model` 检测 `post_publish_mixed_state` 面包屑 → 抛 `AdapterRejected(code=invalid_tree, status=indeterminate)`；成功一次 `save_space` 清除面包屑后放行 | `backend.py::load_space_model`；`test_backend.py::test_n8_strict_entry_*`（拒 / 清后放行） |
| 4 | P1.5 resolver 误报 | rich 页的 `block:` 锚点改判**权威内容**（`ast.contains_block`，与 `validate_space` 同口径）；plain 页保持现行为（派生块号不承诺跨编辑稳定）。先红后绿见交付报告 | `snapshot/document.py::_reference_resolver`；`test_snapshot_document.py::test_plain_link_to_rich_extension_anchor_is_not_unresolved` |
| 5 | P1.4-D-8 | `PinTarget(kind=snapshot)` 复用账本形态 `SNAP_ID_RE`（`ledger.py` 提升为公开常量 + `is_snap_id()`），不放过账本永远认不出的 id | `store/ledger.py`、`store/pins.py`；`test_pins.py::test_snapshot_target_rejects_ledger_incompatible_id` |
| 6 | P1.4-D-10 | `space init` 与 `save_space` 落盘 Space 级 `.gitignore`（只忽略 `.wiki/objects/`、`.wiki/trash/`、`.wiki/.stage-*`）；**已有文件不覆盖** | `layout.ensure_space_gitignore`、`backend.init_space/save_space`；`test_backend.py::test_d10_*`（2 条） |
| 7 | P1.4-D-13 | `CasStore.copy_out(digest, target)` 读侧流式：源对象分块读出、目标同目录暂存 + `os.replace`、失败不留半个文件；FS 实现让目标经 `fsops` 防护并**拒绝写进 `.wiki/objects|trash`** | `store/cas.py`、`store/fs_impl.py`；`test_store_fs.py::test_copy_out_*`（正常 / 2 MiB 分块 / 越界目标拒） |

## P1.6 新增落地口径

| 编号 | 内容 | 理由 |
|---|---|---|
| **P16-1** | 命令面 19 条（space/page/content/file/verify/snapshot/gc/pin），全部 `@receipt_command` + 单行 JSON stdout；用法错误经 `run_app` 映射退出码 3 | forge 惯法；MCP 桥将按同一 typer 面派生（本批不做 MCP） |
| **P16-2** | 错误码映射（域内细节码 → forge 词表）：`PinNotFound → pin_conflict`（details.missing=true）、`PlanStale → plan_mismatch`、`PlanProblems → invalid_tree`、`GcApplyIncomplete → invalid_tree + status=partial`（部分未知=退出码 2；details 带 moved/failed）、`ledger_parent_mismatch/duplicate_snapshot → snapshot_conflict`、`ledger_unknown_snapshot → snapshot_not_found`、`snapshot_semantic_hash_mismatch → object_corrupt`、`snapshot_schema_unsupported → schema_unsupported`、其余域内码按语义落 `invalid_tree` / `usage_error` / `io_error`。**forge 词表本批不增删**（冻结 32 项）；词表外的写未知码（如 `write_indeterminate`）落 `invalid_tree + status` 以求退出码 2（P13-15） | 02 P1.6「错误码全集冻结」：只做映射、不改词表；词表没有 `pin_not_found` 这类粒度，用 `pin_conflict + missing` 表达「目标不在表里」 |
| **P16-3** | `capabilities` 增 `commands` 与 `irreversible`（gc apply / gc purge / pin remove）：MCP 桥派生时按该清单排除不可逆动作 | 01 §2.6「不可逆动作不进 MCP 面」前置参数化 |
| **P16-4** | `snapshot create` 的账本 `trigger` = `{"kind":"command","label":...}` 的紧凑 JSON 文本（≤200 字符，label ≤160）；**库不自动打快照** | 显式版本法；trigger 是账本自由文本字段（P14-18） |
| **P16-5** | `snapshot create` 在严格入口之后**再读一次** `load_space` 取一致性等级（不进语义哈希） | 严格入口只返回模型、不返回 `LoadResult`；两次扫描的代价远小于在 CLI 复制一份严格判定（会漂移） |
| **P16-6** | `pin remove --target` 的 kind **按主表推断**（先查 object 再查 snapshot，均无则拒绝），不新增 `--kind` | 单一参数即可覆盖两类目标；主表是权威，推断不产生歧义 |
| **P16-7** | `readable_implemented` 随命令面升级：`get_page` / `read_content` / `get_file` / `list_*` / `export_snapshot` 从 planned 移入 implemented；`resolve_alias` 仍 planned（解析只走 ID） | 能力声明必须如实（D6 原则）；P1.6 之前这些名字确实没有入口 |

## P1.6 随批登记（不改码，归 backlog）

| 项 | 内容 | 归属 |
|---|---|---|
| `restore` 物理物化 | `model_from_semantics` 只重建语义；物化到工作树（git checkout + CAS 物化）仍未做 | P1.7 / P1.9 |
| `plan/apply` 通用握手 | 本批命令按动作直接执行；`plan_id + 10min 过期 + operation_id 幂等` 通用握手未落（仅 `gc` 有 plan_hash 绑定） | P1.7（与 arca 业务层组合绑定一起） |
| `git_commit` 捷径字段 | 01 §2.5 的 FS 特化字段仍缺；账本严格读，加字段须同步改读侧（P14-2） | P1.9 |
| 暂存残留清理入口 | `.wiki/.stage-*` / `objects/.staging/*` 仍只报告（P14-11） | P1.8 |
| `added_by` 审计字段 | `wiki-pins/v1` 未加操作者字段（会改 schema） | P1.7 |
| `compress` 命令面 | 账本 `append_compress` 已有原语，CLI 未开放压缩动作 | P1.7 |

## P1.6 返修轮（初审打回：2×P1 / 2×P2 / 3×P3）

> 初审打回 2×P1 + 2×P2 + 3×P3；经理逐条裁定后返修。先红后绿记录见交付报告。

| 编号 | 判据（返修后的事实） | 落点 / 测试 |
|---|---|---|
| **P1-A** | `space init` 的 space_id 合法化双保险：名字先 `slugify` 规范化，不带 `space_` 前缀的补上；**已带前缀的保留原样**但仍过 `validate_space_id`（非法字符 → `usage_error`）。任何成功路径产出的 space_id 必过 `core.identity.ids` 校验 | `cli.py::_space_id_for`；测试 3 条（默认名→page list 可用 / `--name demo`→`space_demo` / `space_bad name`→usage_error） |
| **P1-B** | `space init` 不再静默覆盖：目标目录含**任何非隐藏既有条目** → `target_not_empty`（消息列出冲突项，一个字节不写）；`--force` 显式放行且**只写 Space 必需文件**（`.wiki/space.json`、根 `page.json`/`index.md`、`.gitignore`），其它文件不动；既存 Space 的 `space_id` 不被 `--force` 改写。隐藏条目（`.gitignore`/`.wiki`）不触发拒绝 | `backend.py::init_conflicts`/`init_space(force=)`、`cli.py::_space_init`；测试 4 条（PRECIOUS 拒 / force 保留用户文件 / 空目录正常 / force 不改身份） |
| **P2-C** | `verify.placeholders` 不再只收 `bytes_unavailable`：族码集合 `{bytes_unavailable, file_bytes_unavailable, file_missing}`（正文/元信息 + 附件两族），均为证据链断口 | `cli.py::_PLACEHOLDER_CODES`；测试 1 条（云占位 → 两个族码都列出） |
| **P2-D** | `copy_out` 受管域比较改 `os.path.normcase`（Windows 大小写不敏感）：`.wiki\OBJECTS\x` 不再绕过检查 | `fs_impl.py::_copy_target`；测试 1 条（大小写变体目标拒） |
| **P3-5** | `pin add --object` 的摘要形状由 CLI 前置校验，错误码 `usage_error`（用户输入错误统一）；`pins_invalid` 仍保留给「pins.json 数据损坏」 | `cli.py::pin_add`；断言更新 1 条 |
| **P3-6** | 快照动作组合提取为 `arca_wiki.actions.snapshot_into_store(...)`（严格读 → 投影 → 文档/附件字节入 CAS → 账本追加）与 `materialize_blobs(...)`；CLI 只做参数与回执。**为何单列 `actions.py` 而非 `snapshot/` 包**：`snapshot` 只准依赖 core（架构闸门），动作必须同时触达 adapters+store | `src/arca_wiki/actions.py`；测试 1 条（CLI 经 spy 走同一函数 + 直接调用语义哈希一致） |
| **P3-7** | `space inspect` 的 `usable` 接入 space_id 校验（与 `verify` 同口径）：新增 `AdapterCapability.space_id/space_id_valid`，非法 id 报 `invalid_space_id`（notes）且 status=`invalid`，不再 `usable=true` | `backend.py::inspect`、`cli.py::space_inspect`；测试 1 条 |
| **P3-8** | 双扫描 TOCTOU（严格读与一致性读之间外部写者）**登记 backlog**，本批不改 | P1.7 / P1.9 |

新增细节码 `snapshot_blob_mismatch`（附件字节与清单 sha256/size 不符，映射 `object_corrupt`→退出码 4）。

## P1.7 P 轨验收（目录站）· 透明性登记（2026-11-30 闭合轮）

| 编号 | 内容 | 归属 |
|---|---|---|
| **P17-1** | 注入层级透明性：P3-01 中断与 P3-05 不可读为**进程内函数级注入**（替换 `fsops.publish_staged` / `fsops.read_guarded`），非 OS 级故障；P3-04 成环为 OS 级（`mklink /J`）。**OS 级中断未覆盖**；OS 级不可读已由初审 `attrib +O` 探针证明可行 | 后续强化项（OS 级故障注入） |
| **P17-2** | `aw snapshot create` 帮助文案与 mixed 行为不一致：开放目录下 CLI 无法声明独占读窗口，快照恒为 `mixed`（实测回执 `consistency=mixed`），帮助未说明该限制 | ✅ 已修（P1.8）：帮助改为「严格入口只拒坏树/未闭合发布；开放目录下 consistency=mixed 仍提交，无损证明需声明独占读窗口」；`test_cli.py::test_snapshot_create_help_documents_mixed_consistency` + `test_snapshot_create_on_open_directory_commits_mixed` 钉住 |
| **P17-3** | 验收判据 P1-08（产物落盘存在性）降为**辅助证据**（`status=aux`，不计 pass）；P1-02 目标站 CLI 读面推后（`test_cli` 已覆盖 CLI 面） | 已采纳（初审建议） |
| **P17-4** | 站点覆盖：目录站通过；**SQLite 站待 P1.9**；MongoDB 站未排期。库未实现 `import_snapshot`（验收以公开 API 组合导入，语义包/权威包分列）；目录后端无 `operation_id`/恢复日志（P3 弱证据） | P1.8 / P1.9 |

> 验收证据：`scripts/acceptance_p.py`、`docs/acceptance-p-track.{json,md}`；本轮新增 P1-11「三站 `semantic_hash` 显式相等」与 P2-03/P2-04 正文权威回读断言。

---

# P1.8 · skill 同源偏离与施工口径登记

> 契约基准：`01-目标与设计.md` §2.1（五功能三投影）与 §2.7（发布模式）+ `02-施工路线图.md` P1.8
> + forge `docs/skill-format-v1.md`（格式 v1）+ `docs/skill-same-source.md`（本批设计）。
> 编号沿用 `P18-n`。**零改 forge 仓**（原语够用性见 P18-2）。

| 编号 | 内容 | 理由 | 裁决 |
|---|---|---|---|
| **P18-1** | 模板文件用 `SKILL.md.tmpl` + stdlib `string.Template`（`$tool_version` 式占位），**不是**路线图字面的 `SKILL.md.j2` | 路线图写「SKILL.md.j2 模板」，同句要求「stdlib 或手写占位，不引 jinja2 新依赖」；叫 `.j2` 却不用 jinja 会让后来者误以为有 jinja 语义（尤其是 `{}` 与 `$` 的区别）。改名 `.tmpl` 让占位语法自解释 | 已采纳（等价机制，路线图「或等价模板机制」允许） |
| **P18-2** | forge `skills.inject` / `verify` **绑死自身包**（`PACKAGE = "arca_forge"`，无 source 参数），无法直接注入成员包的 skill。wiki 侧因此自建**注入流程**（渲染 → 写盘 → 元数据 → 判定），但**复用 forge 的定义**：`content_sha256_of` / `collect_target_entries` / `validate_skill_name` / `validate_skill_index` / `SKILL_META_FILENAME` / `SKILL_META_SCHEMA` | 任务要求「复用 forge 原语，不重造」；实测 forge 原语无 `source` 入口。**不越仓改 forge**（本批只动 wiki）；取证：`test_skill_inject.py::test_forge_verify_reads_our_injection` 证明 forge 自己的 `verify()` 能读我们写的元数据（同 schema、同哈希口径） | 已采纳（wiki 侧）；forge 侧建议后续给 `inject/verify` 加 `source_entries=` 参数，届时 wiki 改调（登记为 forge 待办，不在本仓施工） |
| **P18-3** | `commands_sha256` 的覆盖范围 = 命令名 + 参数（名字/位置或旗标/类型/必需/默认/多值/标志）+ **帮助文案**；摘要是 RFC 8785 JCS 规范化 JSON 的 SHA-256 | 只覆盖参数形状会漏掉「说明改了、skill 该更新」这类漂移；帮助文案正是代理可读面的一部分（命令表就渲染它）。代价是改帮助必须重渲染——由 `test_skill_render.py` 强制，成本可忽略 | 已采纳（P1.8） |
| **P18-4** | 注入目标布局名 = `project`（`<cwd>/.agents/skills`）与 `user`（`~/.agents/skills`）；`--target` 收布局名**或**显式目录，布局名优先 | forge 规范只写「多目标布局属 P1.8」，未规定目录。`.agents/` 是家族跨工具约定（不绑单一宿主），`project` 相对 cwd 使「按仓库注入」成为默认 | 已采纳（P1.8）；若 1.0 前需要绑定宿主私有目录（如 `~/.claude/skills`），在 `LAYOUTS` 增一行即可，不改渲染与校验 |
| **P18-5** | `aw skill render --check` 是**独立构建闸门**，未接进 `build.py` | wiki 仓没有自己的构建入口（`build.py` 在联邦根，属 P5.3 发布链）；本批的构建期防守由 `test_skill_render.py` 承担（`python build.py test` 已覆盖）。render 命令先做出来，接线留发布链批次 | 已采纳（P1.8）；P5.3 接 `build.py` 时在 verify 阶段加一次 `aw skill render --check` |
| **P18-6** | `research-cycle` skill 的 v1 接手协议改写**不在本仓施工**：该 skill 属 `study-arca`（业务层），wiki 仓只提供基建 | 01 §6 承接表把「research-cycle → B5 独立代理接手验收」登记进 P1.8 的**技能基建**，但修订那份协议要碰 arca 仓的 skill 内容 | **移交 P6.2**（arca 侧），本批只交基建与格式 v1 兼容性 |
| **P18-7** | 本轮 skill 无 `skill-index.json`（单入口文件，navigation 写在 SKILL.md 的「先读哪一节」表） | 格式 v1 §4 明确「没有索引清单是合法的 v1 skill」；单文件 skill 加清单只是把同一份导航写第二遍。`validate_skill_index` 已在 verify 里接好，将来拆 topic 树即可用 | 已采纳（P1.8） |


---

# P1.9 · SQLite 后端偏离与施工口径登记

> 权威映射：`物理映射-数据库.md` §1；契约：`契约-Adapter.md` §1 + §12.3。
> 编号沿用 `P19-n`；DDL 全文与能力表见 `docs/sqlite-backend.md`。

| 编号 | 内容 | 理由 | 裁决 |
|---|---|---|---|
| **P19-1** | DDL 落共享内核 `arca_wiki/sqlite_schema.py`；store 实现落 `store/sqlite_impl.py`（任务字面为 `adapters/sqlite/store_impl.py`） | adapters 与 store 互不 import 是 P1.4 铁律；两侧都需要同一份表形状，按 fsops 先例提升为共享内核。架构闸门只登记 `sqlite3` 与 `arca_wiki.sqlite_schema`，不放宽层禁 | 已采纳（等价落位） |
| **P19-2** | 父引用：复合 FK + 每连接 `PRAGMA foreign_keys=ON`；写事务内 `defer_foreign_keys=ON` + 先整体删后整体插 + 插入父先序 | 自引用外键对「先删父」敏感；defer 让全量替换不受删序阻碍，父先序让环/悬空父尽早暴露 | 已采纳 |
| **P19-3** | BLOB 上限 `MAX_BLOB_BYTES = 100 MiB`，超限拒绝（`object_write_failed` / `invalid_tree`），不截断不写半份 | 契约「BLOB 超过后端大小上限时拒绝」；上限是后端口径，变更改共享内核常量 | 已采纳 |
| **P19-4** | 修订内容派生：Page = canonical JSON 摘要前 16 位 / File = sha256 前 16 位 / Space = 页+关系+规范别名行摘要；保存时写、读取时复算并 notice 不一致 | 与 P13-4 同口径；复算不静默相信可被外部改写的列，`load→save→load` 稳定 | 已采纳 |
| **P19-5** | 一致性诚实声明：写入 `transaction-atomic`；读取 `atomic=False` / `observed` 需声明无外部写者且 `data_version` 未变 / 默认 `mixed`；条件写 `supported`（事务内比较 `spaces.revision`） | 契约 §12.3；SQLite 事务只保证库内一致读，不覆盖库文件外部字节写者 | 已采纳 |
| **P19-6** | 别名物理住址归一：页别名入库 `aliases` 表（Space scope），读回统一 `AliasRecord` | 语义合表与目录站的「page.json vs aliases.json」同款归一；三维 diff 仍等价 | 已采纳 |
| **P19-7** | `FileRecord.locations` 由库内位置派生；原始宿主路径不进库 | 语义投影不保存宿主路径/修订；字节权威在 `file_blobs` | 已采纳 |
| **P19-8** | 一个库文件只承载一个 Space（`spaces` 多行 → `multiple_spaces_in_file`）；`save_space` 入口以 `SELECT count(*)` 前置拒绝，删除仍按 `WHERE space_id` 限定 | P1.9 最小读写；跨 Space 命名空间不在本批引入。写入侧前置拒绝避免「多行库被 save 静默压成单行」 | 已采纳（D4 终修收紧） |
| **P19-9** | 账本 `line_bytes` 为权威（`read_ledger` 重放），展开列仅供查询；CAS 整块 BLOB；pins 整表替换写 | 两种后端共用同一读口径；BLOB 后端无目录结构可流式读 | 已采纳 |
| **P19-10** | 不落派生索引（沿用 P14-14）；两套修订词表继续并存（P13-16：core `rev-<数字>` vs 物理层 `rev-<hex>`） | P1.6 命令层统一未做；P1.9 只补物理后端，不擅自动命令面 | 已采纳（保持两套并登记） |
| **P19-11** | `journal_mode=DELETE` 的取舍：单文件可移植（无 `-wal`/`-shm` 残留）为王牌；代价是无 WAL 并发读、写事务 `EXCLUSIVE` 阻塞（实测读不被阻塞）。P1.6+ 若需并发读可改 WAL（一行 PRAGMA），但破坏单文件语义 | 契约《物理映射-数据库》要求文件字节可移植；本批验收判据是「复制 `.db` 即整个 Space」，WAL 旁文件会让该判据失效。并发读需求未在 P1 出现，故先取可移植性 | 已采纳（D6 终修登记）；改 WAL 须同步改单文件判据与验收 |

## P1.9 backlog（初审 D2/D3/D5/D7/D8/D9）

以下为**已知但本批不修**的缺口，登记供后续批次排期（不改变本批 P1-09 结论）：

| 编号 | 缺口 | 建议 |
|---|---|---|
| **D2** | DDL 约束缺口：`relations.source_kind/target_kind` 无 CHECK、端点无 FK；`aliases.scope` 与 `space_id` 无一致性约束 | 端点枚举用 CHECK；跨行引用由 core 不变量兜底，DB 约束作第二道闸后补 |
| **D3** | 同父 `order` 唯一无 DB 兜底（仅 core `validate_space` 判） | 可加 `UNIQUE(space_id, parent_id, order_key)`（注意 root parent NULL 的 SQLite 唯一语义） |
| **D5** | 存储级错误码过粗（SQLite `sqlite3.Error` 统一映射 `invalid_tree` / `object_write_failed`） | 细分 `sqlite_busy` / `sqlite_disk_full` / `sqlite_corrupt` 等，并与 forge 退出码映射对齐 |
| **D7** | 契约字面名 `blobs` / `bytes_ref` 与实现表名 `cas_blobs` / `file_blobs` 不对齐，未在文档显式登记 | 在 `docs/sqlite-backend.md` 增加「契约名 ↔ 实现表名」对照 |
| **D8** | ledger/pins 未纳入三后端参数化对跑（当前 ledger 只跑 Memory↔SQLite，pins 只跑 SQLite） | P1.9+ 把 `Ledger`/`PinStore` 契约用例参数化到 Memory/FS/SQLite（对齐 P14-14 惯法） |
| **D9** | 验收条目小不对称（P1-09 未逐项展开子判据计数，P1-11 标题仍写「三站」） | 验收报告模板化时统一条目粒度与标题 |

---

# P1.10 · 三层适配偏离与施工口径登记

> 设计来源：`_dev/ark-refoundation/research/p2-session-design.md`（Session 元类）+ v4 草案 §3.3（叙事层）。
> 三层适配关系全文见 `docs/three-layer-adaptation.md`；本表只登记**契约/口径层面的偏离**。编号沿用 `P110-n`。

| 编号 | 内容 | 理由 | 裁决 |
|---|---|---|---|
| **P110-1** | 快照信封新增**可选** `scope` 字段（`full` 省略 / `subtree:<page_id>`）；账本快照行同款可选字段；`full` 时序列化省略，既有快照与账本字节不变 | R1 子树快照需要「这份凭证覆盖哪棵子树」的登记位；契约 Snapshot §1 的信封字段集未预留扩展位，按「可选增补 + 缺省=full」扩展，`from_mapping` 同时接受两种字段集 | 已采纳（P1.10）；旧文档/旧账本零迁移 |
| **P110-2** | 子树语义投影的边界归一：子树根 `parent_id=None`、跨边界 Relation 排除、外部地址端点保留 | 单根不变量要求收窄模型只有一个根；跨边界关系若保留会产生「指向子树外对象」的 unresolved 噪音，子树快照不替外部对象作证 | 已采纳（P1.10）；diff 对 scope 不同一律 unproven（`scope_mismatch`），不做跨范围对账 |
| **P110-3** | `fsops.write_guarded` 增 `if_match_sha256`（含 `MATCH_ABSENT="absent"`），`revision_conflict` 复用 forge 词表值；账本 append / pins 替换 / `save_space` 覆盖均接线 | R2「文件级条件写」；原实现一律 `unsupported`（目录后端无法证明无外部写者）。本批把它定位为**单写者乐观锁**（条件复核 + 同卷替换），不声明跨进程互斥；`save_space(expected_revision=...)` 继续保持 `capability_unsupported` | 已采纳（P1.10）；SQLite 侧用 `expected_revision` + `expected_file_sha256` 行级校验 |
| **P110-4** | `PageRecord.generated` / `page.json.generated` 为**可选**字段（只在 True 时落盘）；`PageMeta` 的未知字段基准改为显式 `PAGE_META_KEYS`；SQLite `pages.generated` 列（DDL v2 + 幂等迁移） | R3「Page 级生成标记」；契约 Page §2 字段表无该位。只在 True 时落盘保持既有 page.json 字节不变；生成标记不进语义投影与哈希（presentation 事实），但进 Page 修订（翻转可检测） | 已采纳（P1.10） |
| **P110-5** | `list_files` 的 `schema` 过滤 = 读 JSON 载体（`application/json` / `*+json`）**顶层 `schema` 字段**；目录后端参数名 `schema`、SQLite 参数名 `schema_filter`；不可读/非法 JSON 一律拒绝 | R4「按类型检索」；契约没有「文件 schema」这一概念，卡文件（`files/session.json` 等）的类型身份写在字节内顶层 `schema`。lint 不接受「读不出就当没有」，因此 fail-closed | 已采纳（P1.10）；media_type 支持精确与 `type/*` 通配 |
| **P110-6** | 账本 `head` 语义收窄为「**全 Space 链（scope=full）**的末条活跃快照」；子树链用 `head_of(scope)` / `walk_of(scope)`；父指针按 scope 各自成链 | 同一账本承载多 scope 时，字面末条可能属于子树链；若 head 仍取「末条活跃快照」，全 Space 快照的父指针会被子树快照污染。既有账本全是 full，行为与 P1.9 完全一致 | 已采纳（P1.10） |
| **P110-7** | 旧 v1 库（`pages` 无 `generated` 列）的**读路径**自动迁移到 v2：`load_space` / `load_subtree_model` 检测 `PRAGMA user_version < SCHEMA_VERSION` 后，在 `BEGIN IMMEDIATE` 内执行加列迁移再继续读；迁移失败返回 `schema_outdated`（附迁移提示），`load_subtree_model` 的裸 `OperationalError` 映射为 `invalid_tree` | P2-1：迁移原先只在 `connect(create=True)` 触发，读旧库直接 `sqlite_unreadable`/裸 `OperationalError`。选**自动迁移**而非仅报错：迁移是**加列 + 默认值 0** 的幂等 DDL，单写者底座下读前自愈最用户友好；用事务包住保证「列与版本号」整体提交/回滚，只读介质则诚实降级为 `schema_outdated` | 已采纳（P1.10 终修） |

## P1.10 终修 backlog（不改码）

| 编号 | 缺口 | 建议 |
|---|---|---|
| **P3-2** | 跨 scope 压缩未定义：同一账本多 scope 时，`compress` 的 seq 区间/终态归属仍按全局区间处理 | P1.11+ 定义按 scope 的压缩边界（区间不跨 scope、终态归属该 scope 链）并补对账测试 |
| **P3-4b** | 子树快照的 CAS 对象闭合「完整证据链口径」：当前验收已把 document + 子树文件字节镜像进 `cas_blobs`，但未定义「所有 recovery 对象是否都必须被 pin/账本引用」的强口径 | 与 GC 四类根 / 账本审计一并设计；如需重构证据链口径，另立批次 |

## P7 性能批 · P7.2 校验目录缓存 / P7.3 增量写（2026-12-04）

| 编号 | 内容 | 理由 | 裁决 |
|---|---|---|---|
| **P72-1** | `.wiki/catalog.json`（`wiki-catalog/v1`）：逐文件 `{path, size, mtime_ns, sha256, verified_at}`；`load_space(deep=False, catalog_write=False)` | 任务书要求 stat 级校验目录。目录是**派生缓存**（可删、自动重建、不进语义），因此放 `.wiki/` 并进 Space 默认 `.gitignore`；`catalog_write` 默认关以保持契约 §12.1「扫描默认只读」字面成立，产品层显式开启 | 已采纳（P7.2）；目录损坏 → `unusable` 退化全量并重建，不阻断 |
| **P72-2** | 命中口径 = `(size, mtime_ns)` 相同即信任目录 sha256；`file_verify={mode,hits,hashed,hash_at,note}` | stat 缓存**不是无损证明**（mtime 可伪造）。所以不升级一致性等级（仍 `mixed`），回执给出「哈希真实算出的时间窗口」与逃生门提示；`--deep` / `SA_DEEP_VERIFY=1` 全量重哈希 | 已采纳（P7.2）；已知缺口见 arca D-83（同长度改写+还原 mtime 需 deep 才看得见） |
| **P72-3** | `fsops.stat_guarded(root, relative, dir_cache=...)`：普通树走免 realpath 的快路径，遇重解析点退回 `resolve_inside` | 829MB Space 上 `resolve_inside` 的 `getfinalpathname` 实测 11156 次（~0.6s）。快路径只省「无链接树」的重复解析；安全语义靠「遇重解析点即退回完整防护」保持 | 已采纳（P7.2）；adapter 依赖白名单补 `datetime`（verified_at 需要 UTC 时间戳） |
| **P73-1** | `save_space` 默认增量：只暂存/发布/回读字节变了的产物；`SaveResult.published` = 真发布，新增 `skipped`；新增 `force=True` 逃生门 | 契约 §12.2「最后校验整组后像」的前提写进 docstring：发布过的逐项回读，跳过项依赖「目录命中」或「逐字节比较相同」。`prune`/`stale` 仍以模型全量产物为基准 | 已采纳（P7.3） |
| **P73-2** | `layout.render_space(..., payload_filter=callable)`：第一遍只问每个 File 的目标落点，第二遍只给需要写的补字节 | 原实现让 `_resolve_blobs` 读全部 File 字节再全量暂存——增量写必须能「不读不改的 790MB」。用回调而不是复制 `_file_relative_name` 的命名逻辑（碰撞处理只允许一份实现） | 已采纳（P7.3） |
| **P73-3** | `save_space` 的写回后目录刷新（`_refresh_catalog`）在写窗口内、后像校验之后执行；失败只影响下次速度 | 目录是加速器不是正确性前提；写失败不能掩盖真正的发布结果 | 已采纳（P7.3） |

## 1.0.1 维护批 · 页面正文基线（2026-12-04）

| 编号 | 内容 | 理由 | 裁决 |
|---|---|---|---|
| **V101-1** | 新增 `.wiki/page-baseline.json`（`wiki-page-baseline/v1`）：逐页 `{page_id, path, body_sha256, endorsed_at}`；只由 `save_space` 成功后背书、`init_space` 背书空根页；读路径永不写 | P7.2 终端追查的缺口：页面正文没有预期声明，篡改只能被「更新记录」不能「检出」。catalog 不能承担这个职责——它是**观测缓存**，读路径会刷新它，读一次就能把篡改吸收成新事实。基线是**期望声明**，与写路径的「我知道刚写了什么」对齐 | 已采纳（1.0.1）；与 P72-1 的 `.gitignore` 不同，基线**进 git**（不含本机 mtime，跨机器可复现） |
| **V101-2** | 摘要口径 = **逻辑正文**（plain：解码 + 行尾归一后的文本；rich：AST 规范 JSON）。Markdown 投影不进摘要；`page_body_drift` 是 **Notice**，arca 落 P7.2 体检的 WARN | 手改 plain 页 `index.md` 是 docs 语义允许的编辑方式（它就是正文权威），硬判成结构错误会破坏「可手改」定位。CRLF 另存与 mtime 变化不算篡改（契约 §9 同口径）；rich 页投影漂移已有 `projection_drift` 口径，不重复报告 | 已采纳（1.0.1）；「偏离 = WARN，下一次受管写重新背书」写成 `SaveResult.page_verify.drifted_before`，把静默接受变成显式接受 |
| **V101-3** | 基线缺失 → `absent`、损坏 → `unusable`，都不阻断读取、不出 drift；下一次受管写重建 | 1.0.1 之前的 Space 没有基线，不能因缺文件就报错或把全部页面报成漂移；「读不到就不假装读到」与 P72-1 同哲学 | 已采纳（1.0.1）；arca 体检把 absent 标 WARN 并提示跑一次受管写 |
