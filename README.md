<p align="center">
  <img src="tanvil.svg" alt="" width="72" height="72">
</p>
<h1 align="center">Tanvil</h1>
<p align="center">
  Research US stocks and options on one ledger.<br>
  <strong>Python 3.11–3.12 · Rust · Windows &amp; Linux · MIT</strong>
</p>
<p align="center">
  <a href="#english">English</a> · <a href="#简体中文">简体中文</a> ·
  <a href="#downloads">Downloads</a> · <a href="#下载">下载</a> ·
  <a href="https://github.com/Spectrum0529/Tanvil/archive/refs/heads/main.zip">Source ZIP</a>
</p>

## English

Write a strategy in Python, run it in Rust, then inspect every trial in a local, read-only workbench. Tanvil accounts for stocks, options and cash together, so you can trace a portfolio return back to positions, fees and financing.

| Research question | Where to start |
| --- | --- |
| Does a signal survive a longer holding period? | [Factor diagnostics](tanvil/diagnostics.py) compare horizons and signal lags. |
| How much did strategy selection help in sample? | [Walk-forward and purged validation](tanvil/validation.py) record each fold. [DSR and PBO](tanvil/stats.py) help assess selection bias. |
| What drove the result? | [Attribution](tanvil/attribution.py) reconciles returns with the ledger. [Option analysis](tanvil/options.py) covers quotes and risk scenarios. |

### Downloads

**1.1.17 · build 2** adds an English and Simplified Chinese workbench. The engine and workspace format remain at 1.1.17. Choose a wheel for **64-bit CPython 3.11 or 3.12**. Both include the compiled engine.

| Platform | Wheel |
| --- | --- |
| Windows x64 | [Download for Windows](https://raw.githubusercontent.com/Spectrum0529/Tanvil/main/wheels/tanvil-1.1.17-2-cp311-abi3-win_amd64.whl) |
| Linux x86-64, glibc 2.34+ | [Download for Linux](https://raw.githubusercontent.com/Spectrum0529/Tanvil/main/wheels/tanvil-1.1.17-2-cp311-abi3-manylinux_2_34_x86_64.whl) |

[SHA-256 checksums](wheels/SHA256SUMS) · [MIT license](LICENSE) · [Third-party notices](THIRD_PARTY_NOTICES.txt)

### Quickstart

Open a terminal in the download folder. Use the commands for your platform. The first install uses pip to fetch dependencies, including DuckDB, NumPy and Optuna.

**Windows x64 · PowerShell**

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install .\tanvil-1.1.17-2-cp311-abi3-win_amd64.whl
```

**Linux x86-64 · Bash**

```bash
python3 -m venv .venv
.venv/bin/python -m pip install ./tanvil-1.1.17-2-cp311-abi3-manylinux_2_34_x86_64.whl
```

Already running 1.1.17 with its dependencies? Use that environment, skip the venv creation step and add `--force-reinstall --no-deps` after `pip install` to replace the earlier build.

### Compare two signals

Save this as `demo.py`. The example generates three years of synthetic prices for 80 stocks. It compares five-day reversal with ten-day momentum, each selecting the top 10% of stocks.

```python
import tanvil as tv

market = tv.prepare_market(tv.demo_market(stocks=80, years=3, seed=42))
with tv.Session(market, workspace="tanvil-demo") as session:
    trials = session.evaluate_batch([
        {"factor": "cs_rank(-momentum(5))", "top_pct": 10},
        {"factor": "momentum(10)", "top_pct": 10},
    ])

for i, trial in enumerate(trials, start=1):
    print(f"{i}  {trial['net_return']:+.2%}  {trial['max_drawdown']:.2%}")
```

| Platform | 1. Run the backtests | 2. Open the workbench |
| --- | --- | --- |
| Windows | `.\.venv\Scripts\python.exe -I demo.py` | `.\.venv\Scripts\tanvil.exe ui --workspace tanvil-demo` |
| Linux | `.venv/bin/python -I demo.py` | `.venv/bin/tanvil ui --workspace tanvil-demo` |

The two rows show trial number, net return and maximum drawdown. Open **Compare** to inspect both equity curves. Results come from simulated data. The repository includes no market feed or research database.

### Workbench language and privacy

- Click **EN** or **中文** in the header at any time. The initial language follows your browser, with English as the fallback. Switching keeps the current view and leaves your research records, report contents and API fields unchanged.
- Translations ship with Tanvil. When browser storage is available, the preference is saved for the same local address and port. Add `--port 8765` to the UI command to reuse a port.
- Keep the launch URL private. It contains the access token for your workspace. Press `Ctrl+C` to stop the server.
- Optional [MCP tools](tanvil/mcp_server.py) run over standard input and output. An external client using `tanvil mcp --workspace tanvil-demo --research-only` can record new research. Owner decisions and holdouts remain restricted. No cloud account is needed for the demo.

### Build and contribute

With Python, Rust and a native linker installed (MSVC on Windows), run `python -m pip install .` in an isolated environment at the repository root. Explore the [Python API](tanvil/__init__.py), [workbench](tanvil/_ui_assets/) and [Rust engine](engine/src/).

Bug reports and pull requests are welcome. Include a small synthetic example, the expected result and what happened. Remove tokens, private paths and workspace files before sharing.

---

## 简体中文

用 Python 编写策略，交给 Rust 引擎回测，再到本机的只读工作台逐项检查结果。Tanvil 把美股、期权和现金记在同一本账上，方便追查持仓、费用与融资成本分别如何影响组合收益。

| 想弄清的问题 | 从哪里入手 |
| --- | --- |
| 拉长持有期之后，信号还有效吗？ | 用[因子诊断](tanvil/diagnostics.py)比较不同持有期和信号滞后。 |
| 样本内表现有多少来自反复选优？ | 用[走步验证与净化交叉验证](tanvil/validation.py)逐折复盘，再用 [DSR 和 PBO](tanvil/stats.py)评估选择偏差。 |
| 组合收益从哪里来？ | 用[收益归因](tanvil/attribution.py)核对账本，通过[期权分析](tanvil/options.py)查看报价和风险情景。 |

### 下载

**1.1.17 · 第 2 版安装包**新增英文与简体中文工作台切换。引擎和工作区格式保持在 1.1.17。以下安装包均已包含编译好的引擎，适用于 **64 位 CPython 3.11 或 3.12**。

| 平台 | 安装包 |
| --- | --- |
| Windows x64 | [下载 Windows 版](https://raw.githubusercontent.com/Spectrum0529/Tanvil/main/wheels/tanvil-1.1.17-2-cp311-abi3-win_amd64.whl) |
| Linux x86-64，glibc 2.34 或更高 | [下载 Linux 版](https://raw.githubusercontent.com/Spectrum0529/Tanvil/main/wheels/tanvil-1.1.17-2-cp311-abi3-manylinux_2_34_x86_64.whl) |

[核对 SHA-256](wheels/SHA256SUMS) · [MIT 许可证](LICENSE) · [第三方许可](THIRD_PARTY_NOTICES.txt)

### 快速安装

在下载目录打开终端，执行对应平台的命令。首次安装时，pip 会下载 DuckDB、NumPy 和 Optuna 等依赖。

**Windows x64 · PowerShell**

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install .\tanvil-1.1.17-2-cp311-abi3-win_amd64.whl
```

**Linux x86-64 · Bash**

```bash
python3 -m venv .venv
.venv/bin/python -m pip install ./tanvil-1.1.17-2-cp311-abi3-manylinux_2_34_x86_64.whl
```

如果已有装好依赖的 1.1.17 环境，可直接使用原环境，跳过创建虚拟环境的步骤，在 `pip install` 后加上 `--force-reinstall --no-deps` 即可替换旧安装包。

### 比较两个信号

把下面的代码保存为 `demo.py`。示例生成 80 只股票的三年模拟行情，比较五日反转和十日动量两种信号。每种策略都选出排名前 10% 的股票。

```python
import tanvil as tv

market = tv.prepare_market(tv.demo_market(stocks=80, years=3, seed=42))
with tv.Session(market, workspace="tanvil-demo") as session:
    trials = session.evaluate_batch([
        {"factor": "cs_rank(-momentum(5))", "top_pct": 10},
        {"factor": "momentum(10)", "top_pct": 10},
    ])

for i, trial in enumerate(trials, start=1):
    print(f"{i}  {trial['net_return']:+.2%}  {trial['max_drawdown']:.2%}")
```

| 平台 | 1. 运行回测 | 2. 打开工作台 |
| --- | --- | --- |
| Windows | `.\.venv\Scripts\python.exe -I demo.py` | `.\.venv\Scripts\tanvil.exe ui --workspace tanvil-demo` |
| Linux | `.venv/bin/python -I demo.py` | `.venv/bin/tanvil ui --workspace tanvil-demo` |

输出的两行依次列出试验编号、净收益率和最大回撤。打开**试验对比**即可查看两条净值曲线。示例结果来自模拟数据，仓库不含真实行情或研究数据库。

### 界面语言与隐私

- 点击页眉的 **EN** 或 **中文** 随时切换。首次打开时，中文浏览器使用简体中文，其他浏览器默认使用英文。切换时保留当前视图，研究记录、报告原文和 API 字段保持原样。
- 两套译文均随安装包提供。浏览器允许本地存储时，会为同一地址和端口记住语言偏好。要固定端口，可在启动工作台的命令末尾加上 `--port 8765`。
- 启动链接含有访问工作区的令牌，请勿分享。按 `Ctrl+C` 停止服务。
- 可选的 [MCP 工具](tanvil/mcp_server.py)通过标准输入输出与外部客户端通信。客户端以 `tanvil mcp --workspace tanvil-demo --research-only` 启动时，可以登记新研究，决策和留出集权限仍由所有者保留。运行示例无需云端账号。

### 从源码构建与参与贡献

安装 Python、Rust 和本机链接器（Windows 需要 MSVC）后，在仓库根目录用独立环境执行 `python -m pip install .`。可以从 [Python 接口](tanvil/__init__.py)、[工作台](tanvil/_ui_assets/) 和 [Rust 引擎](engine/src/) 开始阅读源码。

欢迎提交问题和合并请求。报告问题时，请附可复现的最小模拟示例、预期结果和实际表现。分享前请移除令牌、私人路径和工作区文件。
