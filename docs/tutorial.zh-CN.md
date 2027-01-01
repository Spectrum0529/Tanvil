# Tanvil 使用教程

[English](tutorial.md) · [下载](../README.zh-CN.md#下载) · [快速开始](../README.zh-CN.md#快速开始) · [安装说明](https://github.com/Spectrum0529/Tanvil/blob/v1.1.17%2Bbuild.3/downloads/README.md)

从创建 `.venv` 的目录开始，后续命令都在同一个终端里运行，确保相对路径指向同一工作区。全程使用模拟数据，无需订阅行情。

## 1. 跑两次回测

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

## 2. 定位回撤，再改一个参数

1. 执行上表的工作台命令。在**试验对比 → 试验排行**里勾选两条试验，按**净收益**排序，将每一行和脚本输出的信号对应起来。
2. 点击**定位最大回撤**，拖动滑块，对比两条策略在同一交易日的表现。点击图例可以隐藏或恢复对应曲线。
3. 按 `Ctrl+C` 停止服务。只把 `momentum(10)` 这一行的 `"top_pct": 10` 改为 `"top_pct": 20`。再次运行 `demo.py`，重新打开同一工作区。新增试验应显示 `+85.85%` 和 `6.22%`。与原来的十日动量策略对比，就能看到扩大持股范围对这次回测的影响。

如果工作台是空的，先检查当前目录和 `--workspace` 指向的位置。Python 脚本负责记录试验，工作台读取指定工作区的结果。

## 3. 用后续行情验证选优过程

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

## 4. 逐项核对结果

| 工作台页面 | 操作与看点 |
| --- | --- |
| **因子研究** | 比较各信号与未来 1、5、20 个交易日收益的秩相关性。 |
| **选优复盘** | 点击**下一折**查看训练期选中的策略，再点击**查看样本外表现**，在净值曲线上定位这段测试窗口。 |
| **过拟合审验** | 在**研究组**中选择 `full`，点击**运行审验**。即使只勾选部分曲线，折减夏普比率（DSR）和回测过拟合概率（PBO）仍按整个研究组计算。 |
| **诊断视图** | 打开 `momentum.json`，查看固定策略的收益归因。 |
| **离线报告** | 打开 `walk.html`。停止服务后，也可以直接用浏览器打开 `tanvil-study/reports/walk.html`。 |

![走步验证的第 2 折。蓝色区域为交易日编号 379 至 504 的样本外测试区间。](walk-zh.png)

图中选的是第 2 折。着色区间 `[379, 505)` 包含 126 个交易日。点击**定位折首**和**定位折末**查看两端的净值。回撤按整条净值曲线计算，峰值可能出现在这一折之前。

## 更多示例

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

输出 `2.45 -1.61` 分别表示初始模型价格及其变化量，尚未乘以合约乘数。使用真实历史合约时，需向 [`tv.load`](../tanvil/data.py) 同时传入 `option_manifest` 和 `option_quotes`。

</details>

## 界面语言与隐私

- 点击页眉的 **EN** 或 **中文** 随时切换。首次打开时，中文浏览器使用简体中文，其他浏览器默认使用英文。切换时保留当前视图，研究记录、报告原文和 API 字段保持原样。
- 两套译文均随安装包提供。浏览器允许本地存储时，会为同一地址和端口记住语言偏好。要固定端口，可在启动工作台的命令末尾加上 `--port 8765`。
- 启动链接含有访问工作区的令牌，请勿分享。按 `Ctrl+C` 停止服务。
- 可选的 [MCP 工具](../tanvil/mcp_server.py)通过标准输入输出与外部客户端通信。客户端以 `tanvil mcp --workspace tanvil-demo --research-only` 启动时，可以登记新研究，决策和留出集权限仍由所有者保留。运行示例无需云端账号。

## 从源码构建与参与贡献

安装 Python、Rust 和本机链接器（Windows 需要 MSVC）后，在 [Build 3 源码](https://github.com/Spectrum0529/Tanvil/tree/v1.1.17%2Bbuild.3)根目录用独立环境执行 `python -m pip install .`。可以从 [Python 接口](../tanvil/__init__.py)、[工作台](https://github.com/Spectrum0529/Tanvil/tree/v1.1.17%2Bbuild.3/tanvil/_ui_assets) 和 [Rust 引擎](../engine/src/) 开始阅读源码。

欢迎提交问题和合并请求。报告问题时，请附可复现的最小模拟示例、预期结果和实际表现。分享前请移除令牌、私人路径和工作区文件。
