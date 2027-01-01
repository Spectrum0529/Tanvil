<p align="center">
  <img src="tanvil.svg" alt="" width="72" height="72">
</p>
<h1 align="center">Tanvil</h1>
<p align="center">
  Research US stocks and options on one ledger.<br>
  <strong>Python 3.11–3.12 · Rust · macOS · Windows · Linux · MIT</strong>
</p>
<p align="center">
  <a href="#english">English</a> · <a href="#简体中文">简体中文</a> ·
  <a href="#tutorial">Tutorial</a> · <a href="#使用教程">使用教程</a> ·
  <a href="#downloads">Downloads</a> · <a href="#下载">下载</a> ·
  <a href="https://github.com/Spectrum0529/Tanvil/releases/tag/v1.1.17%2Bbuild.3">Release · 正式版</a>
</p>

## English

Write a strategy in Python, run it in Rust, then inspect every trial in a local, read-only workbench. Tanvil accounts for stocks, options and cash together, so you can trace a portfolio return back to positions, fees and financing.

| Research question | Where to start |
| --- | --- |
| Does a signal survive a longer holding period? | [Factor diagnostics](tanvil/diagnostics.py) compare horizons and signal lags. |
| How much did strategy selection help in sample? | [Walk-forward and purged validation](tanvil/validation.py) record each fold. [DSR and PBO](tanvil/stats.py) help assess selection bias. |
| What drove the result? | [Attribution](tanvil/attribution.py) reconciles returns with the ledger. [Option analysis](tanvil/options.py) covers quotes and risk scenarios. |

### Downloads

[**Tanvil 1.1.17 · Build 3**](https://github.com/Spectrum0529/Tanvil/releases/tag/v1.1.17%2Bbuild.3) fixes curve loading and audits in Safari. All six ZIPs include the compiled engine, the bilingual UI 3 workbench and two examples using simulated data. The engine and workspace format remain at 1.1.17.

Choose one ZIP for **64-bit CPython 3.11 or 3.12**. Match the architecture of your Python interpreter. On Apple Silicon, use native arm64 Python if possible.

| System | Python architecture | Download |
| --- | --- | --- |
| macOS · Apple Silicon | arm64 | [Mac-Apple-Silicon.zip](https://github.com/Spectrum0529/Tanvil/releases/download/v1.1.17%2Bbuild.3/Tanvil-1.1.17-3-Mac-Apple-Silicon.zip) |
| macOS · Intel | x86_64 | [Mac-Intel.zip](https://github.com/Spectrum0529/Tanvil/releases/download/v1.1.17%2Bbuild.3/Tanvil-1.1.17-3-Mac-Intel.zip) |
| Windows | x64 / AMD64 | [Windows-x64.zip](https://github.com/Spectrum0529/Tanvil/releases/download/v1.1.17%2Bbuild.3/Tanvil-1.1.17-3-Windows-x64.zip) |
| Windows | ARM64 | [Windows-ARM64.zip](https://github.com/Spectrum0529/Tanvil/releases/download/v1.1.17%2Bbuild.3/Tanvil-1.1.17-3-Windows-ARM64.zip) |
| Linux · glibc 2.34+ | x86_64 | [Linux-x64.zip](https://github.com/Spectrum0529/Tanvil/releases/download/v1.1.17%2Bbuild.3/Tanvil-1.1.17-3-Linux-x64.zip) |
| Linux · glibc 2.28+ | aarch64 | [Linux-ARM64.zip](https://github.com/Spectrum0529/Tanvil/releases/download/v1.1.17%2Bbuild.3/Tanvil-1.1.17-3-Linux-ARM64.zip) |

[Installation guide](downloads/README.md) · [SHA-256 checksums](https://github.com/Spectrum0529/Tanvil/releases/download/v1.1.17%2Bbuild.3/SHA256SUMS) · [MIT license](LICENSE) · [Third-party notices](THIRD_PARTY_NOTICES.txt)

Both Mac packages were tested on macOS 15. The deployment target is 11.0, which has not been tested. The Mac packages have no Apple Developer ID signature or notarization.

### Quickstart

Verify the ZIP against the [checksums](downloads/SHA256SUMS), extract it into a new writable folder and open a terminal **where `requirements.txt` is located**. The first install downloads dependencies. No Rust compiler is required. For Python 3.11 on macOS or Linux, replace `python3.12` with `python3.11`.

**Windows · PowerShell**

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe -I demo.py
.\.venv\Scripts\tanvil.exe ui --workspace tanvil-demo
```

**macOS / Linux · Terminal**

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m pip check
.venv/bin/python -I demo.py
.venv/bin/tanvil ui --workspace tanvil-demo
```

Look for **UI 3** in the header. Keep the launch URL private and press `Ctrl+C` to stop the server. Already using 1.1.17? Follow **Existing 1.1.17 environment** in the extracted `README.md` to reinstall the wheel before reopening your workspace.

### Tutorial

Start in the folder where you created `.venv`. Use the same terminal for each step so relative paths point to the same workspace. The examples use simulated data and require no market subscription.

#### 1. Run two backtests

The ZIP includes this `demo.py` script. It generates three years of prices for 80 stocks. The first signal favors recent five-day losers. The second favors ten-day winners. Each strategy selects the top 10% by its own signal.

```python
import tanvil as tv

market = tv.prepare_market(tv.demo_market(stocks=80, years=3, seed=42))
strategies = [
    {"factor": "cs_rank(-momentum(5))", "top_pct": 10},
    {"factor": "momentum(10)", "top_pct": 10},
]

with tv.Session(market, workspace="tanvil-demo") as session:
    trials = session.evaluate_batch(strategies)

for spec, trial in zip(strategies, trials):
    print(spec["factor"], f"{trial['net_return']:+.2%}", f"{trial['max_drawdown']:.2%}")
```

| Platform | Run the script | Open the workbench |
| --- | --- | --- |
| Windows | `.\.venv\Scripts\python.exe -I demo.py` | `.\.venv\Scripts\tanvil.exe ui --workspace tanvil-demo` |
| macOS / Linux | `.venv/bin/python -I demo.py` | `.venv/bin/tanvil ui --workspace tanvil-demo` |

With seed 42, expect these rows in **signal / net return / maximum drawdown** order.

```text
cs_rank(-momentum(5)) -27.98% 34.18%
momentum(10) +97.44% 5.76%
```

The first strategy lost 27.98% over the full simulated period. Its largest peak-to-trough decline was 34.18%. The script prints drawdown as a positive magnitude. The chart shows the decline below zero.

#### 2. Inspect a drawdown and change one setting

1. Run the workbench command above. In **Compare → Trial rankings**, select both trials. Sort by **Net return** and match each row to the signal printed by the script.
2. Click **Jump to max drawdown**. Move the slider to inspect both strategies on the same trading day. Click a legend entry to hide or restore its curve.
3. Stop the server with `Ctrl+C`. In the `momentum(10)` row only, change `"top_pct": 10` to `"top_pct": 20`. Run `demo.py` again and reopen the same workspace. The new row should show `+85.85%` and `6.22%`. Compare it with the original ten-day strategy to isolate the effect of portfolio size.

If you see an empty workbench, check the folder and the value of `--workspace`. The Python script records trials. The workbench reads the workspace you point it to.

#### 3. Test the selection process on later dates

Stop the server and use the included `study.py`. Five lookback periods and two portfolio sizes give ten candidates. Each fold selects by training Sharpe over 252 trading days, skips one day, then evaluates the selection over the next 126 days. The out-of-sample (OOS) ledger carries positions across folds.

```python
from pathlib import Path

import tanvil as tv

root = Path("tanvil-study")
market = tv.prepare_market(tv.demo_market(stocks=80, years=3, seed=42))
signals = [f"momentum({days})" for days in (2, 5, 10, 20, 40)]
candidates = [{"factor": s, "top_pct": p} for s in signals for p in (10, 20)]

with tv.Session(market, workspace=root) as session:
    session.evaluate_batch(candidates)
    session.factor_diagnostics(factors=signals, horizons=[1, 5, 20])
    walk = session.walk_forward(candidates, train_days=252, purge_days=1, test_days=126)
    attribution = session.attribution({"factor": "momentum(10)", "top_pct": 10})
    print("Folds", len(walk["folds"]))
    print("OOS", f"{walk['continuous']['net_return']:+.2%}")

print("Residual", attribution["accounting_residual_atoms"])
tv.save_diagnostic(root, "momentum.json", attribution)
(root / "reports").mkdir(exist_ok=True)
walk.save_html(root / "reports" / "walk.html")
```

| Platform | Run the study | Open the study workspace |
| --- | --- | --- |
| Windows | `.\.venv\Scripts\python.exe -I study.py` | `.\.venv\Scripts\tanvil.exe ui --workspace tanvil-study` |
| macOS / Linux | `.venv/bin/python -I study.py` | `.venv/bin/tanvil ui --workspace tanvil-study` |

Expect `Folds 3`, `OOS +43.59%` and `Residual 0`. The OOS figure combines the three test windows. The residual checks a separate, fixed ten-day strategy. Zero means that its attribution reconciles to the ledger. These simulated results illustrate the workflow only.

#### 4. Read the evidence

| Workbench tab | What to check |
| --- | --- |
| **Factors** | Compare the rank correlation between each signal and subsequent returns over 1, 5 and 20 trading days. |
| **Selection** | Click **Next fold** to inspect the training winner. Click **View out-of-sample performance** to highlight that fold on the equity curve. |
| **Overfitting** | Choose the `full` cohort under **Cohorts** and click **Run audit**. The deflated Sharpe ratio (DSR) and probability of backtest overfitting (PBO) use the entire cohort, even if you selected fewer curves. |
| **Diagnostics** | Open `momentum.json` to explore the fixed strategy’s attribution. |
| **Reports** | Open `walk.html` or view `tanvil-study/reports/walk.html` directly in a browser after stopping the server. |

#### More examples

<details>
<summary><strong>Load daily bars from CSV or Parquet</strong></summary>

Save these sample rows as `bars.csv`. Use one row per trading date and symbol, with prices in USD and whole, nonnegative share volume.

```csv
date,symbol,open,high,low,close,volume
2025-01-02,AAA,100,103,99,102,5000
2025-01-02,BBB,50,51,48,49,3000
2025-01-03,AAA,102,104,101,103,5500
2025-01-03,BBB,49,52,49,51,3200
```

Save this as `load_bars.py` and run it in place of `demo.py`. The output `2 2` means two dates and two symbols. This small file checks the column layout. A momentum backtest needs a longer history.

```python
import tanvil as tv

bars = tv.load("bars.csv", price_mode="raw", synthetic=True)
print(len(bars.dates), len(bars.symbols))
```

For your own data, replace the path with a CSV or Parquet file, remove `synthetic=True` and pass `tv.prepare_market(bars)` to a session in a fresh workspace. Use `price_mode="adjusted"` for adjusted prices and omit separate split and cash-dividend adjustments to avoid double counting. Duplicate keys and fractional volumes are rejected by default.

</details>

<details>
<summary><strong>Price a call and apply a stress scenario</strong></summary>

Save this as `risk.py` and run it in place of `demo.py`. It prices a 30-day European call with 20% volatility and a 4% annual rate. The scenario moves the underlying from 100 to 95, raises volatility to 23% and advances one day.

```python
import tanvil as tv

call = tv.option_risk(
    "call", spot=100, strike=100, years=30 / 365,
    volatility=0.20, rate=0.04, style="european",
    shocks=[{"spot": -5, "volatility": 0.03, "days": 1}],
)
print(f"{call['price']:.2f}", f"{call['scenarios'][0]['pnl']:+.2f}")
```

The output `2.45 -1.61` gives the initial model price and its change, before any contract multiplier. To work with historical contracts, pass both `option_manifest` and `option_quotes` to [`tv.load`](tanvil/data.py).

</details>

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

[**Tanvil 1.1.17 · Build 3**](https://github.com/Spectrum0529/Tanvil/releases/tag/v1.1.17%2Bbuild.3) 修复了 Safari 下无法加载曲线和运行审验的问题。六份 ZIP 都包含编译好的引擎、双语工作台 UI 3 和两个模拟数据示例。引擎版本和工作区格式仍为 1.1.17。

请使用 **64 位 CPython 3.11 或 3.12**，按 Python 解释器的系统和架构选择一份 ZIP。Apple Silicon 电脑推荐使用原生 arm64 Python。

| 操作系统 | Python 架构 | 下载 |
| --- | --- | --- |
| macOS · Apple Silicon | arm64 | [Mac-Apple-Silicon.zip](https://github.com/Spectrum0529/Tanvil/releases/download/v1.1.17%2Bbuild.3/Tanvil-1.1.17-3-Mac-Apple-Silicon.zip) |
| macOS · Intel | x86_64 | [Mac-Intel.zip](https://github.com/Spectrum0529/Tanvil/releases/download/v1.1.17%2Bbuild.3/Tanvil-1.1.17-3-Mac-Intel.zip) |
| Windows | x64 / AMD64 | [Windows-x64.zip](https://github.com/Spectrum0529/Tanvil/releases/download/v1.1.17%2Bbuild.3/Tanvil-1.1.17-3-Windows-x64.zip) |
| Windows | ARM64 | [Windows-ARM64.zip](https://github.com/Spectrum0529/Tanvil/releases/download/v1.1.17%2Bbuild.3/Tanvil-1.1.17-3-Windows-ARM64.zip) |
| Linux · glibc 2.34+ | x86_64 | [Linux-x64.zip](https://github.com/Spectrum0529/Tanvil/releases/download/v1.1.17%2Bbuild.3/Tanvil-1.1.17-3-Linux-x64.zip) |
| Linux · glibc 2.28+ | aarch64 | [Linux-ARM64.zip](https://github.com/Spectrum0529/Tanvil/releases/download/v1.1.17%2Bbuild.3/Tanvil-1.1.17-3-Linux-ARM64.zip) |

[安装说明](downloads/README.md) · [SHA-256 校验清单](https://github.com/Spectrum0529/Tanvil/releases/download/v1.1.17%2Bbuild.3/SHA256SUMS) · [MIT 许可证](LICENSE) · [第三方许可](THIRD_PARTY_NOTICES.txt)

两款 Mac 包均在 macOS 15 上实测。11.0 是编译部署目标，未在该版本上实测。Mac 包未做 Apple Developer ID 签名或公证。

### 快速安装

先按[校验清单](downloads/SHA256SUMS)核对 ZIP，再完整解压到新的可写文件夹，在 **`requirements.txt` 所在目录**打开终端。首次安装需要联网下载依赖，无需安装 Rust。macOS 或 Linux 使用 Python 3.11 时，请将 `python3.12` 换成 `python3.11`。

**Windows · PowerShell**

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe -I demo.py
.\.venv\Scripts\tanvil.exe ui --workspace tanvil-demo
```

**macOS / Linux · 终端**

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m pip check
.venv/bin/python -I demo.py
.venv/bin/tanvil ui --workspace tanvil-demo
```

工作台页眉应显示 **UI 3**。启动链接含临时令牌，请勿转发。按 `Ctrl+C` 停止服务。已有 1.1.17 环境请先按解压目录 `README.md` 中的「已有 1.1.17 环境」重新安装，再打开原工作区。

### 使用教程

从创建 `.venv` 的目录开始，后续命令都在同一个终端里运行，确保相对路径指向同一工作区。全程使用模拟数据，无需订阅行情。

#### 1. 跑两次回测

解压目录里已有以下 `demo.py` 脚本。它会生成 80 只股票的三年模拟行情。第一条策略偏好过去五天跌幅较大的股票，第二条偏好过去十天涨幅较大的股票。两条策略各自买入信号排名前 10% 的股票。

```python
import tanvil as tv

market = tv.prepare_market(tv.demo_market(stocks=80, years=3, seed=42))
strategies = [
    {"factor": "cs_rank(-momentum(5))", "top_pct": 10},
    {"factor": "momentum(10)", "top_pct": 10},
]

with tv.Session(market, workspace="tanvil-demo") as session:
    trials = session.evaluate_batch(strategies)

for spec, trial in zip(strategies, trials):
    print(spec["factor"], f"{trial['net_return']:+.2%}", f"{trial['max_drawdown']:.2%}")
```

| 平台 | 运行脚本 | 打开工作台 |
| --- | --- | --- |
| Windows | `.\.venv\Scripts\python.exe -I demo.py` | `.\.venv\Scripts\tanvil.exe ui --workspace tanvil-demo` |
| macOS / Linux | `.venv/bin/python -I demo.py` | `.venv/bin/tanvil ui --workspace tanvil-demo` |

使用随机种子 42 时，预期输出如下。三列依次为**信号、净收益率、最大回撤**。

```text
cs_rank(-momentum(5)) -27.98% 34.18%
momentum(10) +97.44% 5.76%
```

第一条策略在整个回测期亏损了 27.98%，期间从峰值到低点的最大跌幅为 34.18%。脚本用正数表示回撤幅度，工作台的回撤曲线则画在零线下方。

#### 2. 定位回撤，再改一个参数

1. 执行上表的工作台命令。在**试验对比 → 试验排行**里勾选两条试验，按**净收益**排序，将每一行和脚本输出的信号对应起来。
2. 点击**定位最大回撤**，拖动滑块，对比两条策略在同一交易日的表现。点击图例可以隐藏或恢复对应曲线。
3. 按 `Ctrl+C` 停止服务。只把 `momentum(10)` 这一行的 `"top_pct": 10` 改为 `"top_pct": 20`。再次运行 `demo.py`，重新打开同一工作区。新增试验应显示 `+85.85%` 和 `6.22%`。与原来的十日动量策略对比，就能看到扩大持股范围对这次回测的影响。

如果工作台是空的，先检查当前目录和 `--workspace` 指向的位置。Python 脚本负责记录试验，工作台读取指定工作区的结果。

#### 3. 用后续行情验证选优过程

停止服务后，使用解压目录里的 `study.py`。5 个回看周期搭配 2 种持股比例，共生成 10 个候选策略。每一折先用 252 个交易日的夏普比率选优，隔开 1 个交易日，再用接下来的 126 个交易日检验入选策略。所有测试窗口共用一本样本外（OOS）账本，持仓跨折延续。

```python
from pathlib import Path

import tanvil as tv

root = Path("tanvil-study")
market = tv.prepare_market(tv.demo_market(stocks=80, years=3, seed=42))
signals = [f"momentum({days})" for days in (2, 5, 10, 20, 40)]
candidates = [{"factor": s, "top_pct": p} for s in signals for p in (10, 20)]

with tv.Session(market, workspace=root) as session:
    session.evaluate_batch(candidates)
    session.factor_diagnostics(factors=signals, horizons=[1, 5, 20])
    walk = session.walk_forward(candidates, train_days=252, purge_days=1, test_days=126)
    attribution = session.attribution({"factor": "momentum(10)", "top_pct": 10})
    print("Folds", len(walk["folds"]))
    print("OOS", f"{walk['continuous']['net_return']:+.2%}")

print("Residual", attribution["accounting_residual_atoms"])
tv.save_diagnostic(root, "momentum.json", attribution)
(root / "reports").mkdir(exist_ok=True)
walk.save_html(root / "reports" / "walk.html")
```

| 平台 | 运行研究脚本 | 打开研究工作区 |
| --- | --- | --- |
| Windows | `.\.venv\Scripts\python.exe -I study.py` | `.\.venv\Scripts\tanvil.exe ui --workspace tanvil-study` |
| macOS / Linux | `.venv/bin/python -I study.py` | `.venv/bin/tanvil ui --workspace tanvil-study` |

预期输出为 `Folds 3`、`OOS +43.59%` 和 `Residual 0`。样本外收益覆盖三段测试窗口。残差单独核对固定的十日动量策略，零表示该策略的归因结果与账本对得上。模拟结果仅用于演示操作流程。

#### 4. 逐项核对结果

| 工作台页面 | 操作与看点 |
| --- | --- |
| **因子研究** | 比较各信号与未来 1、5、20 个交易日收益的秩相关性。 |
| **选优复盘** | 点击**下一折**查看训练期选中的策略，再点击**查看样本外表现**，在净值曲线上定位这段测试窗口。 |
| **过拟合审验** | 在**研究组**中选择 `full`，点击**运行审验**。即使只勾选部分曲线，折减夏普比率（DSR）和回测过拟合概率（PBO）仍按整个研究组计算。 |
| **诊断视图** | 打开 `momentum.json`，查看固定策略的收益归因。 |
| **离线报告** | 打开 `walk.html`。停止服务后，也可以直接用浏览器打开 `tanvil-study/reports/walk.html`。 |

#### 更多示例

<details>
<summary><strong>从 CSV 或 Parquet 导入日线</strong></summary>

将下面几行保存为 `bars.csv`。每个交易日、每个代码各占一行，价格以美元计，成交量为非负整数股数。

```csv
date,symbol,open,high,low,close,volume
2025-01-02,AAA,100,103,99,102,5000
2025-01-02,BBB,50,51,48,49,3000
2025-01-03,AAA,102,104,101,103,5500
2025-01-03,BBB,49,52,49,51,3200
```

把下列代码保存为 `load_bars.py`，将第一步运行命令中的 `demo.py` 替换为这个文件名。输出 `2 2` 表示读到了两个交易日、两个代码。这个小文件用于检查列格式，动量回测还需要更长的历史行情。

```python
import tanvil as tv

bars = tv.load("bars.csv", price_mode="raw", synthetic=True)
print(len(bars.dates), len(bars.symbols))
```

使用自己的行情时，将路径换成 CSV 或 Parquet 文件，去掉 `synthetic=True`，把 `tv.prepare_market(bars)` 传给新工作区的会话。复权行情使用 `price_mode="adjusted"`，请勿再单独叠加拆股和现金分红。重复键和小数成交量默认会被拒绝。

</details>

<details>
<summary><strong>给看涨期权定价并测试压力情景</strong></summary>

把代码保存为 `risk.py`，将第一步运行命令中的 `demo.py` 替换为这个文件名。示例为一份 30 天到期的欧式看涨期权定价，初始波动率为 20%，年利率为 4%。压力情景将标的价格从 100 下调到 95，波动率提高到 23%，同时经过一天。

```python
import tanvil as tv

call = tv.option_risk(
    "call", spot=100, strike=100, years=30 / 365,
    volatility=0.20, rate=0.04, style="european",
    shocks=[{"spot": -5, "volatility": 0.03, "days": 1}],
)
print(f"{call['price']:.2f}", f"{call['scenarios'][0]['pnl']:+.2f}")
```

输出 `2.45 -1.61` 分别表示初始模型价格及其变化量，尚未乘以合约乘数。使用真实历史合约时，需向 [`tv.load`](tanvil/data.py) 同时传入 `option_manifest` 和 `option_quotes`。

</details>

### 界面语言与隐私

- 点击页眉的 **EN** 或 **中文** 随时切换。首次打开时，中文浏览器使用简体中文，其他浏览器默认使用英文。切换时保留当前视图，研究记录、报告原文和 API 字段保持原样。
- 两套译文均随安装包提供。浏览器允许本地存储时，会为同一地址和端口记住语言偏好。要固定端口，可在启动工作台的命令末尾加上 `--port 8765`。
- 启动链接含有访问工作区的令牌，请勿分享。按 `Ctrl+C` 停止服务。
- 可选的 [MCP 工具](tanvil/mcp_server.py)通过标准输入输出与外部客户端通信。客户端以 `tanvil mcp --workspace tanvil-demo --research-only` 启动时，可以登记新研究，决策和留出集权限仍由所有者保留。运行示例无需云端账号。

### 从源码构建与参与贡献

安装 Python、Rust 和本机链接器（Windows 需要 MSVC）后，在仓库根目录用独立环境执行 `python -m pip install .`。可以从 [Python 接口](tanvil/__init__.py)、[工作台](tanvil/_ui_assets/) 和 [Rust 引擎](engine/src/) 开始阅读源码。

欢迎提交问题和合并请求。报告问题时，请附可复现的最小模拟示例、预期结果和实际表现。分享前请移除令牌、私人路径和工作区文件。
