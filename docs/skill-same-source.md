# skill 同源（P1.8）

> 状态：**P1.8 施工定稿**（2026-11-30）。设计权威：`_dev/ark-refoundation/01-目标与设计.md`
> §2.1「单一事实源，三种投影」+ §2.7。格式权威：forge `docs/skill-format-v1.md`。
> 偏离与施工口径：`deviations-core.md` P18-1…P18-7。

本文件回答一个问题：**`aw` 的 agent skill 从哪来、怎么保证它不会说谎。**

## 1. 单一事实源

skill 只有两个手写源，其余全是派生：

| 源 | 位置 | 谁维护 |
|---|---|---|
| 骨架文本（占位模板） | `src/arca_wiki/resources/skill-templates/arca-wiki/SKILL.md.tmpl` | 人（改文案改这里） |
| 命令面 | 运行中的 typer 命令树（`cli.py` 的 `app`） | 人（加/改命令即改这里） |

派生链：

```text
SKILL.md.tmpl ──┐
                ├─→ aw skill render ─→ SKILL.md（生成物，随 wheel 分发）
typer 命令树 ───┘                     └─→ commands_sha256（写进文案 §0 戳表）
```

生成物 `src/arca_wiki/resources/skills/arca-wiki/SKILL.md` **提交进仓**且必须等于现场渲染。
改了模板或命令面：

```powershell
aw skill render --out src/arca_wiki/resources/skills   # 重新生成
aw skill render --check                                # 自检：fresh 必须为 true
```

模板占位（stdlib `string.Template`，**不引 jinja2**）：

| 占位 | 值 |
|---|---|
| `$tool_id` | `study-arca-wiki` |
| `$tool_version` | `arca_wiki.__version__` |
| `$protocol_version` | `arca_wiki.PROTOCOL_VERSION` |
| `$commands_sha256` | 命令面的 JCS 规范化 JSON 摘要（64 位小写 hex） |
| `$command_table` | 从命令面生成的 markdown 命令表 |

模板里出现未登记占位 → 渲染**报错**（`object_corrupt`），不静默留空。

## 2. commands_sha256 的定义

1. walk `typer.main.get_command(app)`，组按鸭子类型判定（`commands` 字典即组），叶子即命令；
2. 每行 = `{name, summary, params[]}`；参数含 `name / kind / flags / type / required /
   default / multiple / is_flag / help`；
3. 行按命令名排序；
4. 载荷 = `{"schema": "arca-wiki/commands/1", "commands": [...]}`，用 **RFC 8785 (JCS)**
   规范化为字节（复用 `arca_wiki.snapshot.canonical.canonical_json`，与快照同一套规范化），
   取 `SHA-256` 裸小写 hex。

推论：**改了命令名、增删参数、改默认值、改帮助文案任一项，摘要都会变**，skill 随即被判过期。

## 3. 三道防漂移

| 层 | 机制 | 落码 | 钉它的测试 |
|---|---|---|---|
| 构建期 | 渲染即戳：`commands_sha256` + 两版本号写进文案；生成物必须等于现场渲染 | `skillpack.render_skill` / `render_report` / `render_to` | `test_skill_render.py`（16 条） |
| 运行期 | 握手：`aw capabilities` 的 `result.protocol_version` 与 `result.skill.commands_sha256` 对比文案 §0 戳 | `skillpack.stamps` / `commands_sha256` + capabilities | `test_skill_protocol.py`（9 条） |
| 导出期 | 校验：注入目标重算 `content_sha256` + 两个戳 + 索引结构 | `skillpack.verify` | `test_skill_inject.py`（21 条） |

CLI 层（`aw skill render/inject/verify` 的回执与退出码）：`test_cli_skill.py`（16 条）。

运行期握手的代理侧动作（写进 skill 文案 §2）：协议版本不等 → **停手**，不执行任何命令；
命令面戳不等 → `aw skill inject --force` 重注入。

## 4. 注入布局（多目标）

| 布局名 | 目录 | 语义 |
|---|---|---|
| `project`（默认） | `<cwd>/.agents/skills/arca-wiki/` | 项目级，跟随仓库 |
| `user` | `~/.agents/skills/arca-wiki/` | 用户全局 |

`--target` 也接受显式目录（**布局名优先**，其余一律当路径）；报告里 `layout` 字段会写回
`project` / `user` / `null`（显式目录）。

注入语义与 forge 对齐：

* 既存（精确名 / 大小写变体 / `dest.exists()` 任一）→ **默认拒绝** `target_not_empty`（退出码 1）；
* `--force` → 先删旧目录再写，避免残留文件污染 `content_sha256`；
* 元数据 `.forge-skill.json`（schema `forge.skill-meta/1`，与 forge 同 schema，另加
  `commands_sha256` 与 `rendered_from` 两个溯源字段）——因此 `af skill verify` 也能读它。

## 5. 校验结论与错误码

`aw skill verify --target <布局>` 的 `result.checks` 四/五项，以及判定优先级：

| check | 含义 | 不等于 match 时 |
|---|---|---|
| `protocol` | 文案戳 `protocol_version` vs 当前工具 | `protocol_unsupported` + `detail_code=protocol_mismatch`（**停手**，退出码 3） |
| `content` | 目标重算 `content_sha256` vs 元数据记录 | `object_corrupt` + `content_sha256_mismatch`（退出码 4） |
| `files` | 元数据 `files` vs 实际文件数 | `object_corrupt` + `files_mismatch`（退出码 4） |
| `skill_index` | 索引清单结构（本 skill 暂无清单） | `schema_unsupported` / `object_corrupt` + `skill_index_mismatch` |
| `commands` / `render` | 文案戳 vs 现场命令面；现场渲染 vs 目标字节 | `operation_conflict` + `skill_outdated`（退出码 3） |

优先级即上表顺序（最具可操作性者先报）：协议失配时连命令面都不必看；内容不符时报篡改
而不是「过期」。

## 6. 边界（诚实声明）

* **未接进 `build.py`**：`aw skill render --check` 是现成的构建闸门，但 wiki 仓没有自己的
  构建入口（联邦根 `build.py` 属 P5.3 发布链）。当前构建期防守由测试承担（P18-5）。
* **forge 原语无 `source` 参数**：注入流程在 wiki 侧自建，只有哈希/元数据/索引校验复用
  forge（P18-2）。取证测试：`test_forge_verify_reads_our_injection`。
* **无 `skill-index.json`**：单入口文件，导航在 SKILL.md「先读哪一节」表（P18-7）；
  `validate_skill_index` 已接在 verify 里，将来拆 topic 树即可用。
* **`research-cycle` 接手协议改写**属 `study-arca` 仓，移交 P6.2（P18-6）。本批只交基建。
