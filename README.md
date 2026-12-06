# study-arca-wiki

Study Arca 承载层：Wiki 业务框架语义 + 物理后端 + 内容版本链。

```text
fsops.py   共享内核：四段式路径防护 + 受管写原语（adapters 与 store 共用）
core/      Space / Page / File / Relation / AST / Snapshot 语义与不变量（零 I/O）
adapters/  本地目录（默认）· SQLite —— 依赖 core + fsops + sqlite_schema
store/     CAS 内容池 + 追加式快照账本 + pins + GC（链基座，后端无关接口）
snapshot/  规范化语义投影（RFC 8785 JCS）+ 三维对账 diff
skillpack.py skill 同源：模板渲染 + 命令面摘要 + 注入 / 校验（三道防漂移）
cli.py     arca-wiki / aw —— 全部命令产出 forge.cli-receipt/1 回执
```

- 版本体系：git = 文本域（Space 级各仓）；CAS + 显式快照链 = 附件域（契约 §2.4/§2.5）
- 语义投影与对账：哪些字段进哈希 / order→排名 / 三维结论（代码内 docstring 即契约）
- agent skill：单源 / 三道防漂移 / `aw skill render|inject|verify`
- 证据红线：被活跃账本引用 / pin 引用的对象不可回收（四类根，显式枚举）
- 崩溃语义：承诺什么、不承诺什么、怎么判定（见 `store/fs_impl.py` 模块文档）
- SQLite 后端：事务与 FK 策略 / 一致性等级 / 100 MiB BLOB 上限
- 三层适配：Session/Network/叙事 → Page 子树/文件/Relation；子树快照 / 条件写 / generated / 按类型检索
- 本库不认识业务（claim/cycle/WorkPackage 是上层 `study-arca` 的事）

安装：

```powershell
pip install study-arca-wiki    # 依赖 study-arca-forge；通常随 study-arca 一并安装
aw --help
```

设计与判例以源码内 docstring 与 `sa.family` 契约为准；
开发仓中的工单、施工记录与设计路线不随本包发布。
