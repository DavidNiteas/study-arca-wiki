# RFC 8785 官方测试向量（fixture）

来源：`rfc8785` 0.1.4 的发行包（sdist）内 `test/assets/`，即 Trail of Bits
[`rfc8785.py`](https://github.com/trailofbits/rfc8785.py) 仓里的官方 6 组向量
（数组 / 法语文本 / 结构 / Unicode / 值 / 边角形态）。上游以 **Apache-2.0** 分发，
允许保留版权与许可声明的再分发；本目录的 `input/` 与 `output/` 逐字节复制自该包
（共 12 个文件，合计 < 2 KB），不做任何改写。

- `input/<name>.json`：待规范化的 JSON 文本（可以带空白与任意键序）。
- `output/<name>.json`：该输入的 RFC 8785 规范形态（UTF-8 字节；**无**尾随换行）。
- 上游另带 `outhex/<name>.txt`（同一期望值的十六进制），本仓未复制——可由
  `output/` 逐字节推出，避免同一事实存两份。

用法见 `tests/test_canonical.py::test_t1_official_six_vectors`：每个向量都必须
**生产实现（`rfc8785`）与手写预言机**双通过。

> 取证记录（P1.5 返修轮）：本机 `raw.githubusercontent.com` 不可达，官方 `testdata/`
> 也不在 `rfc8785` 的 wheel 里；改用 `pip download rfc8785==0.1.4 --no-binary :all:`
> 取 sdist（PyPI 可达），从 `test/assets/` 取出上述文件。上游 LICENSE 为 Apache-2.0，
> 版权归 Trail of Bits 所有。
