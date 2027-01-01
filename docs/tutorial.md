# Tanvil tutorial

[中文](tutorial.zh-CN.md) · [Download](../README.md#download) · [Quickstart](../README.md#quickstart) · [Install help](https://github.com/Spectrum0529/Tanvil/blob/v1.1.17%2Bbuild.3/downloads/README.md)

Start in the folder where you created `.venv`. Use the same terminal for each step so relative paths point to the same workspace. The examples use simulated data and require no market subscription.

## 1. Run two backtests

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

## 2. Inspect a drawdown and change one setting

1. Run the workbench command above. In **Compare → Trial rankings**, select both trials. Sort by **Net return** and match each row to the signal printed by the script.
2. Click **Jump to max drawdown**. Move the slider to inspect both strategies on the same trading day. Click a legend entry to hide or restore its curve.
3. Stop the server with `Ctrl+C`. In the `momentum(10)` row only, change `"top_pct": 10` to `"top_pct": 20`. Run `demo.py` again and reopen the same workspace. The new row should show `+85.85%` and `6.22%`. Compare it with the original ten-day strategy to isolate the effect of portfolio size.

If you see an empty workbench, check the folder and the value of `--workspace`. The Python script records trials. The workbench reads the workspace you point it to.

## 3. Test the selection process on later dates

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

## 4. Read the evidence

| Workbench tab | What to check |
| --- | --- |
| **Factors** | Compare the rank correlation between each signal and subsequent returns over 1, 5 and 20 trading days. |
| **Selection** | Click **Next fold** to inspect the training winner. Click **View out-of-sample performance** to highlight that fold on the equity curve. |
| **Overfitting** | Choose the `full` cohort under **Cohorts** and click **Run audit**. The deflated Sharpe ratio (DSR) and probability of backtest overfitting (PBO) use the entire cohort, even if you selected fewer curves. |
| **Diagnostics** | Open `momentum.json` to explore the fixed strategy’s attribution. |
| **Reports** | Open `walk.html` or view `tanvil-study/reports/walk.html` directly in a browser after stopping the server. |

![The second walk-forward fold highlights trading days 379 through 504 on the out-of-sample equity curve.](walk.png)

The shaded area marks the second test window, `[379, 505)`, covering 126 trading days. Use **Fold start** and **Fold end** to inspect the endpoints. Drawdown uses the full equity curve, so the peak may predate this fold.

## More examples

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

The output `2.45 -1.61` gives the initial model price and its change, before any contract multiplier. To work with historical contracts, pass both `option_manifest` and `option_quotes` to [`tv.load`](../tanvil/data.py).

</details>

## Workbench language and privacy

- Click **EN** or **中文** in the header at any time. The initial language follows your browser, with English as the fallback. Switching keeps the current view and leaves your research records, report contents and API fields unchanged.
- Translations ship with Tanvil. When browser storage is available, the preference is saved for the same local address and port. Add `--port 8765` to the UI command to reuse a port.
- Keep the launch URL private. It contains the access token for your workspace. Press `Ctrl+C` to stop the server.
- Optional [MCP tools](../tanvil/mcp_server.py) run over standard input and output. An external client using `tanvil mcp --workspace tanvil-demo --research-only` can record new research. Owner decisions and holdouts remain restricted. No cloud account is needed for the demo.

## Build and contribute

With Python, Rust and a native linker installed (MSVC on Windows), run `python -m pip install .` in an isolated environment at the root of the [Build 3 source tree](https://github.com/Spectrum0529/Tanvil/tree/v1.1.17%2Bbuild.3). Explore the [Python API](../tanvil/__init__.py), [workbench](https://github.com/Spectrum0529/Tanvil/tree/v1.1.17%2Bbuild.3/tanvil/_ui_assets) and [Rust engine](../engine/src/).

Bug reports and pull requests are welcome. Include a small synthetic example, the expected result and what happened. Remove tokens, private paths and workspace files before sharing.
