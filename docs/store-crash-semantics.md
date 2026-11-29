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
| C3 | **半行不生效**：账本行只有「以 `\n` 结尾且能解析」才算记录；未闭合的尾段计入 `trailing_partial_bytes`。下次追加前按性质处理：**残字节**截掉；**完整 JSON 缺换行**（`ledger_uncommitted_line`）拒绝追加、一个字节都不动，交人工确认 | `ledger.read_ledger` + `FilesystemLedger._repair_tail`；`test_store_crash.py`（4 条） |
| C4 | **写入回执可判定**：`append_*` 返回前会回读确认该行已生效；否则抛 `ledger_write_failed` | `FilesystemLedger._append`；`test_store_crash.py::test_crash_after_complete_append_keeps_record` |
| C5 | **pins 原子替换**：整表写临时文件 → `os.replace`；中断只会留下旧版（或不存在），不会出现半截 JSON | `Pins.encode` + `fsops.atomic_write`；`test_store_crash.py`（2 条） |
| C6 | **GC 不动账本**：apply 只把对象移进 `.wiki/trash/<date>/`；trash 内的东西在 `purge` 之前一直存在 | `FilesystemTrash.sink`；`test_store_fs.py::test_trash_does_not_touch_ledger` |

| # | **不**承诺 | 原因 |
|---|---|---|
| N1 | 掉电后**目录项**一定落盘 | Windows 打不开目录句柄（实测 `PermissionError`），无法 `fsync(dir)`；只依赖 NTFS 元数据日志保证 `os.replace` 的原子可见性 |
| N2 | 并发多写者安全 | 01 §4 判断 1 的边界收窄：单机、单写者；`O_APPEND` 与「同内容幂等」只在单写者前提下成立 |
| N3 | 暂存文件一定被清理 | 崩溃可能留下 `.wiki/objects/.staging/*` 与 `.wiki/.stage-*`（pins/ledger 的原子替换暂存）；它们都会出现在 `inventory().residue`（GC 计划里可见），但 store 不自动删 |
| N4 | 外部工具改写账本后仍一致 | 读侧按行容错并报告（`ledger_compress_audit_mismatch` 等），但不会替你修复历史 |

## 2. 三种崩溃点的可判定状态

| 崩溃点 | 重启后你看到什么 | 你怎么判定 |
|---|---|---|
| 账本写一半（残字节） | 前 N 条有效 + `trailing_partial_bytes > 0` + `ledger_half_line` | 读 → 半行不算记录；追加会自动截掉它 |
| 账本尾行完整但缺换行 | `ledger_uncommitted_line`；该行**不生效** | 追加会被拒（`ledger_uncommitted_line`），字节不动；人工确认后补换行或删行 |
| 账本写完整行后未回执 | 该行**已生效**（`seq` 已占用） | 重放同 `snap_id` 会得到 `ledger_duplicate_snapshot`——说明「上次其实成了」 |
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

## 5. 压缩 = 显式声明「丢弃区间专属字节」（P1.6 `sa compress` 的安全前提）

`compress` 行不是「整理账本」，而是**一次显式的可追溯性取舍**：

- **账本历史不删**：被折叠各行原样留在账本里，`audit_hashes` 存它们的行字节 sha256，
  因此「折叠前是什么」永远可对账；压缩只改变 `walk` 的解释（形成逻辑视图）。
- **对象域产生候选**：被折叠区间**专属**的对象从「活跃引用」移出。它们不是立刻消失，而是
  变成 GC `scan` 的**孤儿候选**；`apply` 还要过 plan-hash + 诊断两道闸才进 trash（30 天可捞）。
- **pin 照常保护**：被 pin 的快照/对象不受压缩影响（GC 根 ②③）。
- **压缩终态永远受保护**：所有 `folded_into`（含被后续压缩折叠的老终态）都是 GC 根 ④——
  区间等价性的审计锚点不会因为「又被折叠一次」而失去保护。

因此 P1.6 的 `sa compress` 必须满足三条前提，缺一不可：

1. **先给证据 pin**：任何「这段历史可能还要解释」的快照先 `pin`，否则压缩后它只剩候选资格；
2. **预演必须列出将变孤儿的对象**（`scan` 的 orphan 清单 + 字节数），交由操作者确认——
   压缩是**不可逆的可追溯性降级**（对象进 trash 后 30 天才物理删，但默认不再受保护）；
3. **压缩只增不删**：任何「顺手清理账本」的想法都不成立（账本永不重写；见 P14-5/P14-7）。

一句话：**压缩省的是「活跃引用面」，不是「历史证据面」。**
