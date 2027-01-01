# <img src="tanvil.svg" alt="" width="32" height="32"> Tanvil

[中文](README.zh-CN.md) · [Download](#download) · [Quickstart](#quickstart) · [Tutorial](docs/tutorial.md)

**Backtest US stocks and options in Python.** Tanvil tracks positions, cash, fees and financing on one USD ledger. Compare strategies in a local, read-only workbench and trace returns back to individual holdings.

![Equity and drawdown for two strategies on the same simulated prices, with both curves marked at trading day 733.](docs/compare.png)

*Five-day reversal reached its deepest drawdown (34.18%) on simulated trading day 733. That day, ten-day momentum was 1.21% below its own peak.*

## Download

[**Tanvil 1.1.17 · Build 3**](https://github.com/Spectrum0529/Tanvil/releases/tag/v1.1.17%2Bbuild.3) includes the Rust engine and two examples. Use **64-bit CPython 3.11 or 3.12**. No compiler or market data subscription is required.

| System | ZIP for your Python architecture |
| --- | --- |
| macOS | [Apple Silicon](https://github.com/Spectrum0529/Tanvil/releases/download/v1.1.17%2Bbuild.3/Tanvil-1.1.17-3-Mac-Apple-Silicon.zip) · [Intel](https://github.com/Spectrum0529/Tanvil/releases/download/v1.1.17%2Bbuild.3/Tanvil-1.1.17-3-Mac-Intel.zip) |
| Windows | [x64](https://github.com/Spectrum0529/Tanvil/releases/download/v1.1.17%2Bbuild.3/Tanvil-1.1.17-3-Windows-x64.zip) · [ARM64](https://github.com/Spectrum0529/Tanvil/releases/download/v1.1.17%2Bbuild.3/Tanvil-1.1.17-3-Windows-ARM64.zip) |
| Linux | [x64 · glibc 2.34+](https://github.com/Spectrum0529/Tanvil/releases/download/v1.1.17%2Bbuild.3/Tanvil-1.1.17-3-Linux-x64.zip) · [ARM64 · glibc 2.28+](https://github.com/Spectrum0529/Tanvil/releases/download/v1.1.17%2Bbuild.3/Tanvil-1.1.17-3-Linux-ARM64.zip) |

[Installation and upgrades](https://github.com/Spectrum0529/Tanvil/blob/v1.1.17%2Bbuild.3/downloads/README.md) · [SHA256SUMS](https://github.com/Spectrum0529/Tanvil/releases/download/v1.1.17%2Bbuild.3/SHA256SUMS) · [Six-platform tests](https://github.com/Spectrum0529/Tanvil/actions/runs/53153592571)

Both Mac builds were tested on macOS 15. They have no Apple Developer ID signature or notarization.

## Quickstart

Check the ZIP against the [checksums](https://github.com/Spectrum0529/Tanvil/blob/v1.1.17%2Bbuild.3/downloads/SHA256SUMS) and extract it into a new writable folder. Open a terminal in the folder containing `requirements.txt`. The first install downloads dependencies. For Python 3.11 on macOS or Linux, use `python3.11` in the first command.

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

Look for **UI 3** in the header. In **Compare → Trial rankings**, select both rows and click **Jump to max drawdown** to reproduce the chart above. Keep the launch URL private. It contains an access token. Press `Ctrl+C` to stop the server.

### Check your results

[The demo script](docs/tutorial.md#1-run-two-backtests) simulates three years of prices for 80 stocks (seed 42). The terminal reports each strategy’s net return and maximum drawdown over the full period.

| Strategy | Net return | Maximum drawdown |
| --- | ---: | ---: |
| Five-day reversal | −27.98% | 34.18% |
| Ten-day momentum | +97.44% | 5.76% |

## Explore the results

- [Does a wider portfolio reduce drawdown?](docs/tutorial.md#2-inspect-a-drawdown-and-change-one-setting) Raise `top_pct` from 10 to 20 and compare runs.
- [Does the winner hold up on later dates?](docs/tutorial.md#3-test-the-selection-process-on-later-dates) Run `study.py` to select from ten candidates and check each winner over a separate 126-day test window.
- [Where did the return come from?](docs/tutorial.md#4-read-the-evidence) Reconcile attribution with the ledger, inspect selection bias and open the offline report.

[CSV, Parquet and option pricing](docs/tutorial.md#more-examples) · [Privacy](docs/tutorial.md#workbench-language-and-privacy) · [Build and contribute](docs/tutorial.md#build-and-contribute) · [MIT](LICENSE) · [Third-party notices](THIRD_PARTY_NOTICES.txt)
