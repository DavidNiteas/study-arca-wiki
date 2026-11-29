"""snapshot 层的错误类型（P1.5）。

两层码沿用 P13-10 / P14-16 的做法：**域内细节码 + P1.6 映射 forge 词表**。
`SnapshotError.code` 是机器可判的字符串；P1.6 冻结词表时再决定收编哪些。

为什么单独一个模块：`canonical` / `document` / `diff` 三个模块都要抛同一族错误，
把基类放在任一个里都会造出「谁 import 谁」的伪依赖。
"""

from __future__ import annotations

from ..core.errors import CoreError

# -- canonical ---------------------------------------------------------------
E_UNSUPPORTED_TYPE = "canonical_unsupported_type"
E_KEY_NOT_STRING = "canonical_key_not_string"
E_TOO_DEEP = "canonical_too_deep"
E_FLOAT_IN_SEMANTICS = "canonical_float_in_semantics"
E_NUMBER_OUT_OF_RANGE = "canonical_number_out_of_range"
E_NUMBER_NOT_INTEGER = "canonical_number_not_integer"
E_DUPLICATE_KEY = "canonical_duplicate_key"
E_NOT_UTF8 = "canonical_not_utf8"
E_INVALID_NUMBER = "canonical_invalid_number"
E_SEMANTICS_SHAPE = "canonical_semantics_shape"
E_DISAGREEMENT = "canonical_disagreement"

# -- document / diff ---------------------------------------------------------
E_SNAPSHOT_SCHEMA = "snapshot_schema_unsupported"
E_SNAPSHOT_MISSING_FIELD = "snapshot_missing_field"
E_SNAPSHOT_SHAPE = "snapshot_semantics_shape"
E_SNAPSHOT_HASH = "snapshot_semantic_hash_mismatch"
E_SNAPSHOT_EXTENSION = "snapshot_extension_payload"
E_SNAPSHOT_BLOB = "snapshot_blob_mismatch"
E_INVALID_TREE = "invalid_tree"
E_DIFF_INPUT = "snapshot_diff_input"


class SnapshotError(CoreError, ValueError):
    """snapshot 层错误基类。`code` 覆盖细节码，`message` 给人看。"""

    code = "snapshot_error"

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"{code}: {message}")


class CanonicalError(SnapshotError):
    """规范化/哈希输入不合法（结构、数字、键、深度、编码）。"""

    code = E_UNSUPPORTED_TYPE


__all__ = [
    "E_DIFF_INPUT",
    "E_DISAGREEMENT",
    "E_DUPLICATE_KEY",
    "E_FLOAT_IN_SEMANTICS",
    "E_INVALID_NUMBER",
    "E_INVALID_TREE",
    "E_KEY_NOT_STRING",
    "E_NOT_UTF8",
    "E_NUMBER_NOT_INTEGER",
    "E_NUMBER_OUT_OF_RANGE",
    "E_SEMANTICS_SHAPE",
    "E_SNAPSHOT_BLOB",
    "E_SNAPSHOT_EXTENSION",
    "E_SNAPSHOT_HASH",
    "E_SNAPSHOT_MISSING_FIELD",
    "E_SNAPSHOT_SCHEMA",
    "E_SNAPSHOT_SHAPE",
    "E_TOO_DEEP",
    "E_UNSUPPORTED_TYPE",
    "CanonicalError",
    "SnapshotError",
]
