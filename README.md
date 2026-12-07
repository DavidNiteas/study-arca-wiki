# study-arca-wiki

Study Arca 承载层：Wiki 业务框架语义 + 物理后端 + **Page 自持内容**。

```text
fsops.py   共享内核：四段式路径防护 + 受管写原语（同卷暂存 + 原子发布）
core/      Space / Page / File / Relation / AST / 不变量（零 I/O）
adapters/  本地目录后端：Page 树、文件清单、Page 自持对象区
snapshot/  规范化语义投影（RFC 8785 JCS）+ 三维对账 diff（纯语义，零 I/O、无持久化）
integrity  complete / history-only / broken 判定（折叠锚点参与）
page_gc    Page 内 GC 的库函数（scan / apply / purge；无 CLI 面）
skillpack  skill 同源：模板渲染 + 命令面摘要 + 注入 / 校验（三道防漂移）
cli.py     arca-wiki / aw —— 全部命令产出 forge.cli-receipt/1 回执
```

## 内容模型

- **文本域**：页面正文、卡、网络、`files/manifest.json`、折叠锚点 → 进项目 git。
- **Blob 域**：附件字节归 **Page 自持**，落 `<page>/files/objects/ab/cd/<sha>`；
  manifest 记 `storage=objects` + sha256 + size；**单一所有者、零去重、不进 git**。
- **manifest**（`wiki-files/v1|v2`）：`path` / `file_id` / `sha256` / `size` /
  `storage: text|objects`；v2 可带 `ref`（上游引用，字节不属于本 Page，verify 记
  `reference-only`，不计 broken）。
- **折叠**：`<page>/files/folds.json`（`arca-wiki/folds/v1`）记 `keep` / `drop` +
  `objects_digest`；只有 `drop` 里的 sha 缺失才判 `history-only`，`keep` 缺失仍 broken。
- **完整性**：`complete / history-only / broken`；`aw verify` 输出 integrity 段。
- **GC**：`page_gc.scan` 产计划、`apply` 写折叠锚点、`purge` 复核后删字节；
  只有库函数，不提供 `aw gc` 命令。

## 已删除（1.2.0 起）

- Space 级 `objects/`、`ledger.jsonl`、`pins.json`、`trash`；
- SQLite 后端（`adapters/sqlite`、`sqlite_schema`）；
- `aw snapshot` / `aw gc` / `aw pin` 命令。

## 命令

```powershell
pip install study-arca-wiki    # 依赖 study-arca-forge；通常随 study-arca 一并安装
aw --help
```

当前命令面（以 `aw --help` 为准）：
`version` / `capabilities` / `verify` / `space` / `page` / `content` / `file` / `skill`。

- `aw verify`：结构 + 清单哈希 + 对象/折叠完整性。
- `aw file copy-out --page --file`：按 Page/File 导出字节（ref 条目报 `reference_only`）。
- `aw skill render|inject|verify`：skill 同源注入与漂移校验。

设计与判例以源码内 docstring 与 `sa.family` 契约为准；
开发仓中的工单、施工记录与设计路线不随本包发布。
