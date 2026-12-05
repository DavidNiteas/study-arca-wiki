"""arca_wiki · Study Arca 承载层（Wiki 基础库）。

分层纪律（01 §2 架构）：
- core/   纯语义，零 I/O，零依赖（Space/Page/File/Relation/AST/不变量）
- adapters/ 物理后端（本地目录 / SQLite），只依赖 core
- store/  链基座三件套（账本接口+CAS 接口+快照文档），独立于 adapters
- interop/ 飞书互操作旁挂（optional，非插件）
- cli.py  arca-wiki / aw 双入口，全部经 forge 协议词表产出回执

设计契约：`_dev/ark-refoundation/01-目标与设计.md` §2.2–§2.5 + 归档 wiki-foundation 契约族。
本库不认识调研/复盘/报告等业务语义——那是 `study-arca`（第三层）的事。
"""

__version__ = "1.0.4"

#: 支持的 schema 集（读对象先比对 schema 字段，不在集合内即 schema_unsupported）
SUPPORTED_SCHEMAS = frozenset(
    {
        "wiki-space/v2",
        "wiki-page/v1",
        "wiki-file/v1",
        "wiki-content/v1",
        "wiki-snapshot/v2",
        "wiki-diff/v1",
        "arca-wiki/snapshot/v1",
    }
)

#: CLI 集成面协议版本（forge 词表）
PROTOCOL_VERSION = "1"

#: 本工具在回执 envelope 中的身份
TOOL_ID = "study-arca-wiki"
