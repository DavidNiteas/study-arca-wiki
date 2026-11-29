"""core · 平台无关的纯语义层（P1.2）。

铁律（本包全体适用，`tests/test_architecture.py` 反向依赖测试守着）：

- 零 I/O：不读文件、不写文件、不碰网络/子进程/时钟以外的环境；只用纯数据结构与纯函数。
- 零物理知识：不知道目录布局、路径、MIME 之外的宿主细节；物理映射归 `adapters/`（P1.3）。
- 依赖方向 core ← adapters/store/interop/cli：core 不 import forge、adapters、store、interop。

内容契约：`_dev/archive/wiki-foundation/source/_dev/wiki-foundation/`
（契约-Page与File.md、契约-BlockAST.md）。层内分工：

```text
identity/ids.py      命名空间 + 时间有序不透明 ID
identity/order.py    六位同级 order（间隙插入 / 确定性重编号）
content/ast.py       wiki-content/v1 块模型 + 规范化 + Plain↔Rich 受限子集转换
content/page.py      PageRecord（wiki-page/v1）
content/file.py      FileRecord（wiki-file/v1）
content/relation.py  RelationRecord（类型化端点 / navigation_entry）
content/alias.py     AliasRecord（同 scope 唯一语义在 space 层）
space/model.py       SpaceModel 聚合 + 派生视图
space/invariants.py  validate_space：不变量分级诊断
space/commands.py    写入命令对象 + apply_command 纯函数（不可变更新）
```
"""
