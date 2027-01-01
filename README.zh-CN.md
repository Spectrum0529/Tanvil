# <img src="tanvil.svg" alt="" width="32" height="32"> Tanvil

[English](README.md) · [下载](#下载) · [快速开始](#快速开始) · [完整教程](docs/tutorial.zh-CN.md)

**用 Python 回测美股和期权。** Tanvil 用同一本美元账本记录持仓、现金、手续费和融资成本。你可以在本机的只读工作台里对比策略，查看每项持仓贡献了多少收益。

![五日反转与十日动量的模拟净值和回撤，光标停在交易日 733。](docs/compare-zh.png)

*在这组模拟行情中，五日反转策略在交易日 733 触及最大回撤 34.18%。同一天，十日动量策略的净值比自身峰值低 1.21%。*

## 下载

[**Tanvil 1.1.17 · Build 3**](https://github.com/Spectrum0529/Tanvil/releases/tag/v1.1.17%2Bbuild.3) 已包含 Rust 引擎和两个模拟示例。请使用 **64 位 CPython 3.11 或 3.12**，无需编译器或行情订阅。

| 系统 | 按 Python 架构选择 ZIP |
| --- | --- |
| macOS | [Apple Silicon](https://github.com/Spectrum0529/Tanvil/releases/download/v1.1.17%2Bbuild.3/Tanvil-1.1.17-3-Mac-Apple-Silicon.zip) · [Intel](https://github.com/Spectrum0529/Tanvil/releases/download/v1.1.17%2Bbuild.3/Tanvil-1.1.17-3-Mac-Intel.zip) |
| Windows | [x64](https://github.com/Spectrum0529/Tanvil/releases/download/v1.1.17%2Bbuild.3/Tanvil-1.1.17-3-Windows-x64.zip) · [ARM64](https://github.com/Spectrum0529/Tanvil/releases/download/v1.1.17%2Bbuild.3/Tanvil-1.1.17-3-Windows-ARM64.zip) |
| Linux | [x64 · glibc 2.34+](https://github.com/Spectrum0529/Tanvil/releases/download/v1.1.17%2Bbuild.3/Tanvil-1.1.17-3-Linux-x64.zip) · [ARM64 · glibc 2.28+](https://github.com/Spectrum0529/Tanvil/releases/download/v1.1.17%2Bbuild.3/Tanvil-1.1.17-3-Linux-ARM64.zip) |

[安装与升级](https://github.com/Spectrum0529/Tanvil/blob/v1.1.17%2Bbuild.3/downloads/README.md) · [SHA256SUMS](https://github.com/Spectrum0529/Tanvil/releases/download/v1.1.17%2Bbuild.3/SHA256SUMS) · [六平台实测](https://github.com/Spectrum0529/Tanvil/actions/runs/53153592571)

两款 Mac 包均在 macOS 15 上实测，未做 Apple Developer ID 签名或公证。

## 快速开始

按[校验清单](https://github.com/Spectrum0529/Tanvil/blob/v1.1.17%2Bbuild.3/downloads/SHA256SUMS)核对 ZIP，解压到新的可写文件夹。在 `requirements.txt` 所在目录打开终端。首次安装需联网下载依赖。macOS 或 Linux 使用 Python 3.11 时，将第一条命令中的 `python3.12` 换成 `python3.11`。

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

工作台页眉应显示 **UI 3**。在「试验对比 → 试验排行」中勾选两条试验，点击**定位最大回撤**即可复现上图。启动链接含临时令牌，请勿转发。按 `Ctrl+C` 停止服务。

### 核对结果

[示例脚本](docs/tutorial.zh-CN.md#1-跑两次回测)用固定的随机种子 42 生成 80 只股票的三年模拟行情。下表列出两条策略在整个回测期的结果，可与终端输出核对。

| 策略 | 净收益率 | 最大回撤 |
| --- | ---: | ---: |
| 五日反转 | −27.98% | 34.18% |
| 十日动量 | +97.44% | 5.76% |

## 继续研究

- [扩大选股范围，回撤会变小吗？](docs/tutorial.zh-CN.md#2-定位回撤再改一个参数) 把 `top_pct` 从 10 改为 20，比较两次结果。
- [训练期胜出的策略，在后续行情中表现如何？](docs/tutorial.zh-CN.md#3-用后续行情验证选优过程) 运行 `study.py`，每折从十个候选策略中选优，再用 126 个交易日检验入选策略。
- [组合收益从哪里来？](docs/tutorial.zh-CN.md#4-逐项核对结果) 核对收益归因与账本，检查选优偏差，查看离线报告。

[数据导入与期权定价](docs/tutorial.zh-CN.md#更多示例) · [隐私](docs/tutorial.zh-CN.md#界面语言与隐私) · [构建与贡献](docs/tutorial.zh-CN.md#从源码构建与参与贡献) · [MIT 许可证](LICENSE) · [第三方许可](THIRD_PARTY_NOTICES.txt)
