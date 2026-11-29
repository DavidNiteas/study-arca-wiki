# store 崩溃语义（P1.4）

> 用途：把「崩溃后到底保证什么」写成可核对的话，避免有人照着 POSIX 配方来审这套代码。
> 依据：`_dev/ark-refoundation/research/tech-deep-dive.md` §3.2.7（`os.replace` 卷边界、
> Windows 无法 `fsync` 目录）、§3.3.4（CAS 写入配方）。
> 代码：`arca_wiki/store/fs_impl.py` + `arca_wiki/fsops.py`。

## 1. 承诺 / 不承诺

| # | 承诺（有测试） | 依据 |
|---|---|---|
| C1 | **对象发布是原子的**：字节先写入同卷暂存文件并 `fsync`，再 `os.replace` 到最终路径。观察者要么看不到对象，要么看到完整字节 | `fsops.stage_bytes` + `publish_staged`；`test_cas.py`、`test_store_crash.py` |
| C2 | **账本只追加**：每次追加是一次 `O_APPEND` 写，既有字节永不被改写（含压缩；压缩也是新行） | `fsops.append_bytes`；`test_store_fs.py::test_ledger_append_never_rewrites_prefix` |
| C3 | **半行不生效**：账本行只有「以 `\n` 结尾且能解析」才算记录；未闭合的尾段计入 `trailing_partial_bytes`，下次追加前被截掉 | `ledger.read_ledger` + `FilesystemLedger._repair_tail`；`test_store_crash.py`（3 条） |
| C4 | **写入回执可判定**：`append_*` 返回前会回读确认该行已生效；否则抛 `ledger_write_failed` | `FilesystemLedger._append`；`test_store_crash.py::test_crash_after_complete_append_keeps_record` |
| C5 | **pins 原子替换**：整表写临时文件 → `os.replace`；中断只会留下旧版（或不存在），不会出现半截 JSON | `Pins.encode` + `fsops.atomic_write`；`test_store_crash.py`（2 条） |
| C6 | **GC 不动账本**：apply 只把对象移进 `.wiki/trash/<date>/`；trash 内的东西在 `purge` 之前一直存在 | `FilesystemTrash.sink`；`test_store_fs.py::test_trash_does_not_touch_ledger` |

| # | **不**承诺 | 原因 |
|---|---|---|
| N1 | 掉电后**目录项**一定落盘 | Windows 打不开目录句柄（实测 `PermissionError`），无法 `fsync(dir)`；只依赖 NTFS 元数据日志保证 `os.replace` 的原子可见性 |
| N2 | 并发多写者安全 | 01 §4 判断 1 的边界收窄：单机、单写者；`O_APPEND` 与「同内容幂等」只在单写者前提下成立 |
| N3 | 暂存文件一定被清理 | 崩溃可能留下 `.wiki/objects/.staging/*` 或 `.wiki/.stage-*`；它们被 `inventory().residue` **报告**（GC 计划里可见），但 store 不自动删 |
| N4 | 外部工具改写账本后仍一致 | 读侧按行容错并报告（`ledger_compress_audit_mismatch` 等），但不会替你修复历史 |

## 2. 三种崩溃点的可判定状态

| 崩溃点 | 重启后你看到什么 | 你怎么判定 |
|---|---|---|
| 账本写一半 | 前 N 条有效 + `trailing_partial_bytes > 0` + `ledger_half_line` | 读 → 半行不算记录；追加会自动截掉它 |
| 账本写完整但未回执 | 该行**已生效**（`seq` 已占用） | 重放同 `snap_id` 会得到 `ledger_duplicate_snapshot`——说明「上次其实成了」 |
| 对象发布前崩 | 对象不存在、`inventory` 里没有、`get` = `object_missing` | 重新 `put` 即可（幂等） |
| 对象半文件（非原子写入者造成） | `size` 偏小、`verify` = `object_corrupt`、`verify_all` 把它列进 bad | `put(正确字节, verify_existing=True)` 覆盖自愈（默认 `put` 是幂等 no-op，不会偷偷重算） |
| pins 替换中崩 | `pins.json` 仍是旧版；`load()` 正常 | 重新 `add` 即可（若旧版已含该目标则按冲突处理） |
| GC 中途崩 | 已移动的在 trash、未移动的仍在池中 | 重跑 `scan`：旧 plan-hash 失效（`gc_plan_stale`），按新计划继续 |

## 3. 为什么不做「删掉半行再重写整个账本」

- 账本是 git 版本化的文本域：整文件重写会让 diff 变成「全文件变更」，丢掉细粒度思考史；
- 整文件重写在崩溃时会丢**有效**历史（写到一半的替换），比「留一行无效尾段」糟得多；
- 半行尾段从未生效，截掉它不改变任何已生效记录——这不是「重写历史」。

## 4. 与 verify 的关系

`cas.verify` / `verify_all` 是**显式**证据检查（`verify --evidence` 的底座），不参与任何自动流程：
崩溃后自愈靠重新 `put`，不是靠后台扫描。`gc` 也不修对象——它只搬孤儿进 trash。
