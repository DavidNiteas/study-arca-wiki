# arca-wiki

> **生成物，勿手改。** 本文件由 `aw skill render --out src/arca_wiki/resources/skills`
> 从 `resources/skill-templates/arca-wiki/SKILL.md.tmpl` 渲染；命令表与
> `commands_sha256` 来自运行中的 typer 命令树。改了模板或命令面后必须重新渲染
> （`tests/test_skill_render.py` 会拦住「生成物 ≠ 现场渲染」）。

`arca-wiki`（`aw`）是 Study Arca 家族的**承载层**工具：管 Space / Page / File /
Relation、快照链（CAS + 追加式账本）、GC、pin。它**不认识业务语义**——claim /
cycle / WorkPackage 是上层 `study-arca`（`sa`）的事。

## 先读哪一节

| 你的问题 | 读这里 |
|---|---|
| 我该不该用这个工具？ | §1 适用范围 |
| 会话刚开始，要不要先握手？ | §2 接手协议（**必读**） |
| 某条命令的参数是什么？ | §3 命令面 |
| 回执里的 status / code / 退出码怎么读？ | §4 回执解读 |
| skill 与工具版本对不上怎么办？ | §2、§5 |

## 0. 版本戳（渲染写入，勿手改）

| 戳 | 值 |
|---|---|
| tool | `study-arca-wiki` |
| tool_version | `0.1.0` |
| protocol_version | `1` |
| commands_sha256 | `6c9d9e879689fef0fa4355bc0c3cae7b24281c073a968a7abb22f3800fbb8131` |

## 1. 适用范围

用 `aw` 当且仅当你需要**物理层操作**：建 / 读 Space、列页、读正文、取文件字节、
打快照、对账快照差异、GC、pin 保护。

操作面优先级（01 §2.6）：**先找 `sa` 的业务操作**（登记来源、改 claim、跑 cycle 等），
`sa` 没有提供的机制才动用 `aw` 的操作面。业务回滚绑业务快照，物理回滚走 `aw`。

## 2. 接手协议（会话开始先做这一步）

1. 跑 `aw capabilities`，取回执里的 `result.protocol_version` 与
   `result.skill.commands_sha256`。
2. 与本文件 §0 的戳逐项比对：
   - `protocol_version` **相等** → 继续；
   - **不相等** → **停手**。协议词表可能已变，不要执行任何写命令；
     先对齐版本（重装工具 + `aw skill inject --force` 重注入本 skill），再重新握手。
3. `commands_sha256` **相等** → 本 skill 的命令面是当前的；
   **不相等** → 本 skill 已过期（工具加了 / 改了命令或参数），
   同样 `aw skill inject --force` 重注入后再开工。
4. 要机器判定时跑 `aw skill verify --target <布局>`：`status=ok` 且
   `result.checks` 全为 `match` 才算通过。失败先读
   `error.details.detail_code`，按 §5 处置。

## 3. 命令面

下表由 `aw skill render` 从 typer 命令树**生成**（不是手写）：命令名、参数、说明
都是当前工具的真身；`commands_sha256` 就是这张表的规范化 JSON 摘要。

| 命令 | 说明 | 参数 |
|---|---|---|
| `aw capabilities` | 能力声明（forge 协议握手入口；含 skill 同源握手块）。 | — |
| `aw content read` | 正文**权威**读取（plain=index.md / rich=content.json）+ 投影降级报告。 | `directory`: 必需，str<br>`--page`: 必需，str |
| `aw file copy-out` | 从 CAS 分块取字节到目标路径（目标经防护；不得写进 `.wiki/objects\|trash`）。 | `directory`: 必需，str<br>`--digest`: 必需，str<br>`--out`: 必需，str |
| `aw file list` | 列出文件（清单事实 + 当前物理路径）；可按 owner / media_type / schema 过滤。 | `directory`: 必需，str<br>`--page`: str<br>`--media-type`: str<br>`--schema`: str |
| `aw gc apply` | 按报告哈希回收孤儿 → trash（不可逆动作：哈希绑定 + 诊断停手）。 | `directory`: 必需，str<br>`--plan-hash`: 必需，str<br>`--allow-problems`: 标志，bool |
| `aw gc purge` | 物理删除某天 trash（不可逆动作：日期必填，不看默认值）。 | `directory`: 必需，str<br>`--date`: 必需，str |
| `aw gc scan` | dry-run：孤儿清单 + 报告哈希（`plan_hash` 是 apply 的唯一凭据）。 | `directory`: 必需，str |
| `aw gc trash` | trash 现状 + 已过保留期的日期（只报告，不自动 purge）。 | `directory`: 必需，str |
| `aw page get` | 单页元信息（含物理绑定、附属文件、别名；rich 页附 block 锚点清单）。 | `directory`: 必需，str<br>`--page`: 必需，str |
| `aw page list` | 列出整棵页树（按 PageId 排序；`path` 是当前物理绑定）。 | `directory`: 必需，str |
| `aw pin add` | 登记一条 pin（快照 xor 对象；重复登记是调用方 bug → 拒绝）。 | `directory`: 必需，str<br>`--snapshot`: str<br>`--object`: str<br>`--reason`: 必需，str |
| `aw pin list` | pin 主表（权威）+ 整表指纹。 | `directory`: 必需，str |
| `aw pin remove` | 移除一条 pin（不可逆：GC 保护随之失效；目标不存在即拒绝）。 | `directory`: 必需，str<br>`--target`: 必需，str |
| `aw skill inject` | 渲染并注入本 skill，写 `.forge-skill.json` 元数据（默认拒绝覆盖，--force 覆盖）。 | `--target -t`: str<br>`--force`: 标志，bool |
| `aw skill render` | 渲染 SKILL.md（戳 tool_version / protocol_version / commands_sha256）；--check 做构建期防漂移。 | `--out`: str<br>`--check`: 标志，bool |
| `aw skill verify` | 重算 content_sha256 + 比对协议/命令面戳 + 索引结构；任一漂移即 invalid。 | `--target -t`: str |
| `aw snapshot create` | 语义投影 → 快照文档 → 字节入 CAS → 账本追加（严格入口只拒坏树/未闭合发布；开放目录下 consistency=mixed 仍提交，无损证明需声明独占读窗口）。 | `directory`: 必需，str<br>`--label`: 必需，str<br>`--parent`: str<br>`--subtree`: str |
| `aw snapshot diff` | 三维对账（书架 / 内容与文件 / 承诺元信息）：`wiki-diff/v1` 报告。 | `directory`: 必需，str<br>`--a`: 必需，str<br>`--b`: 必需，str |
| `aw snapshot list` | 账本里的全部快照（含被压缩折叠的）与活跃 head。 | `directory`: 必需，str |
| `aw snapshot show` | 读一条快照：账本行 + CAS 里的快照文档（校验 semantic_hash）。 | `directory`: 必需，str<br>`--snap`: str |
| `aw space init` | 布局初始化（`.wiki/space.json` + 根页）+ `.gitignore` 落盘（已有文件不覆盖）。 | `directory`: 必需，str<br>`--name`: str<br>`--force`: 标志，bool |
| `aw space inspect` | 能力声明直出（契约 Adapter §1：接口存在 ≠ 当前可用；space_id 非法即不可用）。 | `directory`: 必需，str |
| `aw verify` | 全树合法性：结构 + 清单哈希（load 已校验）+ 面包屑/占位单列报告。 | `directory`: 必需，str |
| `aw version` | 工具版本信息。 | — |

## 4. 回执解读

每条命令都向 stdout 写**恰好一行** JSON（`forge.cli-receipt/1`），人类可读诊断只走 stderr。
不要从 stdout 之外的地方找结论，也不要解析 stderr。

| 字段 | 怎么读 |
|---|---|
| `status` | 写路径：`committed` / `rejected` / `indeterminate` / `partial`；读路径：`ok` / `unavailable` / `invalid` |
| `error.code` | 家族错误码词表（全集见 `aw capabilities` 的 `result.error_codes`） |
| `error.details.detail_code` | 域内细节码（比 `code` 更细，排障先看它） |
| `warnings` | 不影响结论、但要人看一眼的提示 |
| `timing` | `started_at` / `duration_ms` |

退出码四档：`0` 成功 · `1` 拒绝 · `2` 部分未知（`partial` / `indeterminate`）·
`3` 调用错（用法 / 协议 / 能力）· `4` 内部或数据损坏。

写路径的三条纪律：`committed` 才代表落盘成功；`rejected` 表示一个字节都没写；
`partial` / `indeterminate` **必须**先查证再重试（不要盲目重跑）。

## 5. 防漂移与排障

本 skill 有三道防线，全部从同一份事实（模板 + 命令树）推导，不存第二份真相：

| 层 | 在哪发生 | 怎么被发现 |
|---|---|---|
| 构建期 | 渲染时把 `commands_sha256` 与两个版本号戳进本文件 | `aw skill render --check` 报 `render_stale`；测试拦「生成物 ≠ 现场渲染」 |
| 运行期 | 会话开始比对 `aw capabilities` | `protocol_version` 失配 → 停手（§2） |
| 导出期 | 注入目标重算哈希 | `aw skill verify` 报 `skill_outdated` / `content_sha256_mismatch` |

排障顺序：先 `aw skill verify --target <布局>`，看 `result.checks`，再读
`error.details.detail_code`：

1. `protocol_mismatch` → 工具协议升级了：对齐工具与 skill 版本后再开工（**不要**先跑命令）。
2. `skill_outdated` → 工具命令面或模板变了：`aw skill inject --force` 重注入。
3. `content_sha256_mismatch` → 目标文件被改过或注入不完整：**先别信这份 skill**，
   `--force` 重注入；重注入后仍不符则说明包内产物与元数据自相矛盾（工具 bug，报上来）。
4. `files_mismatch` / `skill_index_mismatch` → 结构不自洽，同上按重注入处理。

注入布局（`--target` 取值）：`project` = `<cwd>/.agents/skills`（项目级，默认），
`user` = `~/.agents/skills`（用户全局）；也可以直接给显式目录。
`--force` 是**覆盖**语义：先删旧目录再写，避免残留文件污染 `content_sha256`。

多出来的一段话。
