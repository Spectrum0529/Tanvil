# Tanvil

**1.1.17 · 开源版 · MIT**

Tanvil 是一套本地运行的美股和期权研究工具。用 Python 定义策略，由 Rust 引擎完成回测和美元记账。股票、期权和组合策略可共用一个账户。内置因子诊断、走步验证、过拟合审验、收益归因和只读工作台。

## 下载

已有 64 位 CPython 3.11 或 3.12 的用户可直接安装下列 wheel，无需编译 Rust。

| 平台 | 安装包 |
| --- | --- |
| Windows x64 | [下载 Windows wheel](https://raw.githubusercontent.com/Spectrum0529/Tanvil/main/wheels/tanvil-1.1.17-1-cp311-abi3-win_amd64.whl) |
| Linux x86-64，glibc 2.34 或更高 | [下载 Linux wheel](https://raw.githubusercontent.com/Spectrum0529/Tanvil/main/wheels/tanvil-1.1.17-1-cp311-abi3-manylinux_2_34_x86_64.whl) |

[下载源码 ZIP](https://github.com/Spectrum0529/Tanvil/archive/refs/heads/main.zip) · [核对安装包 SHA-256](wheels/SHA256SUMS)

## 安装

在下载目录打开终端，执行对应平台的命令。首次安装时，pip 会下载 DuckDB、NumPy、Optuna 等依赖。安装包不含行情或研究数据库。

### Windows PowerShell

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install .\tanvil-1.1.17-1-cp311-abi3-win_amd64.whl
.\.venv\Scripts\tanvil.exe --help
```

### Linux

```bash
python3 -m venv .venv
.venv/bin/python -m pip install ./tanvil-1.1.17-1-cp311-abi3-manylinux_2_34_x86_64.whl
.venv/bin/tanvil --help
```

## 跑一次回测

将下列内容保存为 `demo.py`。示例用固定种子生成 80 只模拟股票的三年行情，按五日反转信号选出排名前 10% 的股票。它会创建临时工作区，输出回测摘要和工作区路径。

```python
from pathlib import Path
from tempfile import mkdtemp

import tanvil as tv

workspace = Path(mkdtemp(prefix="tanvil-"))
market = tv.prepare_market(tv.demo_market(stocks=80, years=3, seed=42))
with tv.Session(market, workspace=workspace) as session:
    result = session.evaluate(factor="cs_rank(-momentum(5))", top_pct=10)
    print(result)

print("工作区", workspace)
```

| 操作 | Windows PowerShell | Linux |
| --- | --- | --- |
| 运行示例 | `.\.venv\Scripts\python.exe -I demo.py` | `.venv/bin/python -I demo.py` |
| 打开工作台 | `.\.venv\Scripts\tanvil.exe ui --workspace "工作区路径"` | `.venv/bin/tanvil ui --workspace "工作区路径"` |

将“工作区路径”替换成示例打印的路径。工作台只在本机运行，按 `Ctrl+C` 可以停止服务。模拟结果仅用于了解程序。长期研究请指定新的持久目录，并将不同版本的台账分开保存。

## 从源码构建

安装 Python、Rust 和平台原生链接器后，在仓库根目录使用独立的 Python 环境执行以下命令。Windows 构建需要 MSVC 工具链。

```bash
python -m pip install .
python -I -c "import tanvil as tv; print(tv.__version__)"
```

[Python 接口与工作台](tanvil/) · [Rust 引擎](engine/src/) · [MIT 许可证](LICENSE) · [第三方许可](THIRD_PARTY_NOTICES.txt)
