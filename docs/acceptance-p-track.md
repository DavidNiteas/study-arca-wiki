# P1.7 · P 轨验收报告（目录站 + SQLite 站）

- 生成时间：2026-11-30T09:09:49.801627+00:00
- 运行目录：`C:\Users\15067\AppData\Local\Temp\p17-acceptance`
- 结论：pass 26 / fail 0 / aux 1 / skipped 0 / not_covered 1

## 判据 Space 构造核对（§1）

| 项 | 期望 | 实测 |
|---|---|---|
| pages | 4 | 4 |
| parent_edges | 3 | 3 |
| file_ids | 2 | 2 |
| display_blocks | 2 | 2 |
| display_targets | 1 | 1 |
| content_refs | 1 | 1 |
| entries | 1 | 1 |
| aliases | 1 | 1 |

- 待保留字面文本：`<model>.tsv`（B 页 AST 逐字节保留）
- 旧名：`old-b` → `page:page_b`（目标与还原站均可解析）
- 两文件 SHA-256：`ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad`（F/G 同字节、不同 FileId）

## 三维差异表样例（关键摘录）

### p1_source_target

- overall = `equal`，equivalent = `True`
- dimensions = `{"shelf": "equal", "content_files": "equal", "metadata": "equal"}`

### p1_source_target_semantic

- overall = `equal`，equivalent = `True`
- dimensions = `{"shelf": "equal", "content_files": "equal", "metadata": "equal"}`
- expected_degradations: 2 条（content_profile_upgrade）

### p1_target_restore

- overall = `equal`，equivalent = `True`
- dimensions = `{"shelf": "equal", "content_files": "equal", "metadata": "equal"}`

### p1_source_sqlite

- overall = `equal`，equivalent = `True`
- dimensions = `{"shelf": "equal", "content_files": "equal", "metadata": "equal"}`

### p1_sqlite_restore

- overall = `equal`，equivalent = `True`
- dimensions = `{"shelf": "equal", "content_files": "equal", "metadata": "equal"}`


## P1 站（目录站 + SQLite 站）

| 判据 | 结论 | 说明 |
|---|---|---|
| P1-01 | pass | 源站 S：磁盘事实逐项与冻结判据相符 |
| P1-02 | pass | 源站 CLI 读取面（inspect/verify/page list/file list/content read）与基线一致 |
| P1-03 | pass | 源站导出：一致性等级是 observed（声明独占窗口 + 指纹未变 + 无受管写入） |
| P1-04 | pass | 语义包往返 S→T：三维等价；plain→rich 预期升级逐项声明（不伪装为无损字节恢复） |
| P1-05 | pass | 权威载荷包往返 S→T：三维等价且无任何降级（profile 与正文权威字节随包） |
| P1-06 | pass | 反向 T→R：还原到空源端副本后，T↔R 与 S↔R 均三维等价、无降级 |
| P1-07 | pass | 独立抽取：目标站与还原站的父链/FileId 字节/展示/引用/入口/旧名/字面文本逐项相符 |
| P1-08 | aux | 每站产物落盘（快照文档 / 差异报告 / 还原树 / 导入包）——辅助证据，不计 pass |
| P1-11 | pass | 三站 semantic_hash 显式相等（源 = 权威包目标 = 还原；diff equal 之外的独立判据） |
| P1-09 | pass | SQLite 站往返：判据 Space → SQLite 库 → 目录站；三维等价且 semantic_hash 相等 |
| P1-10 | not_covered | MongoDB 站往返 |

## P2 反例

| 判据 | 结论 | 说明 |
|---|---|---|
| P2-01 | pass | 移 B 到 C：归属边 A→B 变 C→B，C 的正文引用仍在，不新建 B |
| P2-02 | pass | 删 A 的独立入口后 B 仍在（入口不是归属） |
| P2-03 | pass | 只改 B 的结论：仅相应正文不同；回读权威逐字为「结论：不支持」 |
| P2-04 | pass | 只改待保留字面文本：仅相应正文不同；回读权威逐字为 `<model>.tsv.bak` |
| P2-05 | pass | 同级 order 重编号但先后不变：书架等价（不按字面排序键判语义） |
| P2-06 | pass | 颠倒 A、C 次序：书架不同（与重编号等价相反） |
| P2-07 | pass | 删除旧名 old-b：仅元信息不同，旧名不再解析到 B |
| P2-08 | pass | 删 F 的第一次展示：F 与第二处展示均保留，仅正文改变 |

## P3 能力与故障

| 判据 | 结论 | 说明 |
|---|---|---|
| P3-01a | pass | 中断注入：部分发布 → indeterminate（不是 committed），面包屑记录已发布前缀，严格入口拒绝 |
| P3-01b | pass | 恢复：重新执行同一次写入后无混合态、面包屑清除，恢复后快照与参考树等价 |
| P3-02 | pass | 重复执行同一次写入：不重复创建页/文件，语义哈希稳定（幂等；无 operation_id 可核对同号异请求） |
| P3-03 | pass | 并发写：同一 Space 已有受管写入在途 → capability_unsupported，且现场一字节未变 |
| P3-04 | pass | 成环注入（junction 回路）：扫描不展开重解析点，不递归、不并入结构，树仍可用 |
| P3-05 | pass | 不可读文件：单列 file_bytes_unavailable，树仍可部分读，严格入口拒绝且不落半套 |
| P3-06 | pass | 修订冲突（条件写）：无排他保证 → capability_unsupported，拒绝判例成立（不取得强写能力认证） |
| P3-07 | pass | 手工复制同 ID：拒绝形成有效快照并列出重复位置，不按名字选赢家、不重复创建 |
| P3-08 | pass | 第三方现场内容：未登记用户文件不被删；Rich 页人工投影稿另存 index.manual.md，不被覆盖 |

## 未覆盖 / 偏离

- SQLite 站已补（P1-09）：adapters/sqlite 最小读写 + 目录→SQLite→目录往返；P3 故障注入仍只跑目录站（SQLite 事务边界由 P1.9 单测覆盖）。
- SQLite 一致性诚实声明：单库事务 = 结构写原子（transaction-atomic）；读取等级 atomic 恒 False，observed 需调用方声明无外部写者（验收用 trusted_window=True），默认 mixed。
- SQLite 别名物理住址归一：页别名落 aliases 表，读回统一为 AliasRecord（语义合表相等；与目录站「.wiki/aliases.json vs page.json」的同款归一）。
- SQLite 不落派生索引（P14-14）；CAS/账本/pins 的库内实现在 store/sqlite_impl.py（adapters 与 store 互不 import；共享 DDL 在 arca_wiki/sqlite_schema.py）。
- SQLite BLOB 上限 100 MiB：超限输入拒绝（object_write_failed），不截断、不写半份；journal_mode=DELETE 保单文件可移植。
- MongoDB 站未覆盖：无声明支持的部署与预算，未排期。P1-10 是 MongoDB not_covered 编号；SQLite 子树快照为 pytest 验收级用例（tests/test_sqlite_subtree.py / test_sqlite_acceptance.py）。
- 库未实现 import_snapshot（契约 Adapter §3）：导入用公开 API 组合（语义包 / 权威载荷包），验收侧组装包；两条路径分开登记，语义包路径含 plain→rich 预期升级。
- 目录后端未实现 operation_id / 恢复日志（契约 Adapter §2）：P3 的「操作号/同号异请求/同号续作」判例无法执行，只能以面包屑 + 状态判定作为弱证据。
- CLI / actions 层无「声明独占读窗口」入口：aw snapshot create 在开放目录恒为 mixed，不能用于无损证明；本验收用 backend.load_space(trusted_window=True) 声明隔离读窗口。
- 条件写（expected_revision）不支持：P3 只取得「拒绝判例通过」，不取得强写能力认证（规程 §4）。
- 别名物理住址归一：导入包把 page.json 的 aliases 优先恢复到 page.json；语义包路径则落在 .wiki/aliases.json（语义层合表，diff 判等）。
- 注入层级（透明性登记）：P3-01 中断与 P3-05 不可读为**进程内函数级注入**（替换 fsops.publish_staged / fsops.read_guarded），非 OS 级故障；P3-04 成环为 OS 级（mklink /J）。OS 级中断未覆盖；OS 级不可读已由初审 attrib +O 探针证明可行，登记为后续强化项。
- aw snapshot create 的帮助文案与 mixed 行为不一致：登记库侧 backlog（P1.8 前修），本批不改码。
