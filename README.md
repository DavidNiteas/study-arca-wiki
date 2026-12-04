# study-arca-wiki

Study Arca 承载层：Wiki 业务框架语义 + 物理后端 + 内容版本链。

```text
fsops.py   共享内核：四段式路径防护 + 受管写原语（adapters 与 store 共用）
core/      Space / Page / File / Relation / AST / Snapshot 语义与不变量（零 I/O）
adapters/  本地目录（默认）· SQLite（P1.9）—— 依赖 core + fsops + sqlite_schema
store/     CAS 内容池 + 追加式快照账本 + pins + GC（链基座，后端无关接口）
snapshot/  规范化语义投影（RFC 8785 JCS）+ 三维对账 diff
skillpack.py skill 同源：模板渲染 + 命令面摘要 + 注入 / 校验（三道防漂移）
cli.py     arca-wiki / aw —— 全部命令产出 forge.cli-receipt/1 回执
```

- 版本体系：git = 文本域（Space 级各仓）；CAS + 显式快照链 = 附件域（01 §2.4/§2.5）
- 语义投影与对账：`docs/snapshot-semantics.md`（哪些字段进哈希 / order→排名 / 三维结论）
- agent skill：`docs/skill-same-source.md`（单源 / 三道防漂移 / `aw skill render|inject|verify`）
- 证据红线：被活跃账本引用 / pin 引用的对象不可回收（四类根，显式枚举）
- 崩溃语义：`docs/store-crash-semantics.md`（承诺什么、不承诺什么、怎么判定）
- SQLite 后端：`docs/sqlite-backend.md`（DDL 回填 / 事务与 FK 策略 / 一致性等级 / 100 MiB BLOB 上限）
- 三层适配：`docs/three-layer-adaptation.md`（Session/Network/叙事 → Page 子树/文件/Relation；R1 子树快照 / R2 条件写 / R3 generated / R4 按类型检索）
- 本库不认识业务（claim/cycle/WorkPackage 是上层 `study-arca` 的事）

安装：

```powershell
pip install study-arca-wiki    # 依赖 study-arca-forge；通常随 study-arca 一并安装
aw --help
```

设计与判例以本仓 `docs/` 为准（快照语义、SQLite 后端、崩溃语义、三层适配、偏离登记）；
开发仓中的工单与设计路线不随本包发布。
