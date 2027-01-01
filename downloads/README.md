# Tanvil 1.1.17 · Build 3

[下载文件 / Release assets](https://github.com/Spectrum0529/Tanvil/releases/tag/v1.1.17%2Bbuild.3)

## 选择安装包 / Choose a package

按 **Python 解释器** 的操作系统与架构选择一份 ZIP。Safari、Edge、Chrome 和 Firefox 共用同一套修复。每份都包含编译好的引擎、双语工作台、教程和两段模拟示例。

Choose one ZIP for your **Python interpreter’s architecture**. The same fix works across browsers. Each ZIP contains the engine, bilingual workbench, tutorial and two simulated examples.

| 平台 / Platform | Python 架构 / Architecture | ZIP |
| --- | --- | --- |
| Mac · Apple Silicon | arm64 | [Mac Apple Silicon](Tanvil-1.1.17-3-Mac-Apple-Silicon.zip) |
| Mac · Intel | x86_64 | [Mac Intel](Tanvil-1.1.17-3-Mac-Intel.zip) |
| Windows | AMD64 | [Windows x64](Tanvil-1.1.17-3-Windows-x64.zip) |
| Windows | ARM64 | [Windows ARM64](Tanvil-1.1.17-3-Windows-ARM64.zip) |
| Linux · glibc 2.34+ | x86_64 | [Linux x64](Tanvil-1.1.17-3-Linux-x64.zip) |
| Linux · glibc 2.28+ | aarch64 | [Linux ARM64](Tanvil-1.1.17-3-Linux-ARM64.zip) |

[SHA-256 校验值 / Checksums](SHA256SUMS)

六个平台的安装包均包含双语工作台 UI 3。已在各自对应的系统和处理器架构上核对 ZIP、包内 Tanvil wheel 和安装后实际加载的引擎的 SHA-256。两版 Python 都从解压目录安装并运行了随包示例。

All six packages include the bilingual UI 3 workbench. On each native platform we checked the SHA-256 of the ZIP, the Tanvil wheel inside it and the engine loaded after installation. Each package was installed from the extracted folder and the examples were run on both Python versions.

## 核对下载文件 / Verify your download

先在 ZIP 所在的文件夹里计算 SHA-256，与 [SHA256SUMS](SHA256SUMS) 中同名文件的 64 位十六进制值对比。也可独立查看[本次验证清单](https://github.com/Spectrum0529/Tanvil/blob/976c5d92efbc701eddcdc8256ad098a32144c389/.github/native/SHA256SUMS)的最后一列。若不匹配，请停止安装。

In the folder containing the ZIP, run the command for your system. Compare all 64 hexadecimal digits with the matching filename in [SHA256SUMS](SHA256SUMS) or the last column of the [verification manifest](https://github.com/Spectrum0529/Tanvil/blob/976c5d92efbc701eddcdc8256ad098a32144c389/.github/native/SHA256SUMS). Stop if they differ.

| 系统 / System | 命令 / Command |
| --- | --- |
| Windows · PowerShell | `Get-FileHash -Algorithm SHA256 -Path .\Tanvil-1.1.17-3-*.zip` |
| macOS · Terminal | `shasum -a 256 Tanvil-1.1.17-3-*.zip` |
| Linux · Terminal | `sha256sum Tanvil-1.1.17-3-*.zip` |

## 首次使用 / First run

1. 安装 64 位 CPython 3.12 或 3.11。用选定的解释器运行 `python -c "import platform, sysconfig; print(platform.python_version(), platform.machine(), sysconfig.get_platform())"` 查看版本和架构。macOS 与 Linux 可将 `python` 替换为 `python3.12` 或 `python3.11`。Apple Silicon 电脑优先使用原生 arm64 Python。
2. 解压到新的可写文件夹。按包内 `README.md` 的命令安装并运行 `demo.py`。首次安装需联网获取 Python 依赖，无需装 Rust、浏览器驱动或额外补丁。
3. 在浏览器里检查页眉的 **UI 3**，选择两条曲线，点击“定位最大回撤”。按 `Ctrl+C` 停止服务。工作台链接含临时令牌，请勿转发。
4. 进阶操作见 `TUTORIAL.md`。运行 `study.py` 后应得到三折、样本外收益 +43.59% 和归因残差 0。以上均为模拟数据。

Use 64-bit CPython 3.12 or 3.11. Check your interpreter with `python -c "import platform, sysconfig; print(platform.python_version(), platform.machine(), sysconfig.get_platform())"`. On macOS or Linux, use `python3.12` or `python3.11` if needed. Extract the ZIP into a new writable folder. Follow the bundled `README.md` to create an environment, install the dependencies and run `demo.py`. Initial installation requires internet access. No compiler or browser driver is needed. Look for **UI 3** in the header. Try **Jump to max drawdown** with both curves selected. Keep the launch URL private. Press `Ctrl+C` to stop the server.

## 已有工作区 / Existing workspaces

请先停止旧服务，按包内升级命令替换同版本安装包，再从原工作目录打开旧工作区。版本号仍为 1.1.17，普通安装可能跳过同版本包。无须删除数据库或重建工作区。

Stop the server and use the upgrade instructions in the ZIP. The engine version remains 1.1.17, so pip may skip an ordinary reinstall. Reopen the workspace from the original working directory. No database migration is required.

Mac 在 macOS 15 上实测。11.0 是部署目标，最低系统未实测。未做 Apple Developer ID 签名或公证。Linux 使用 glibc。Windows ARM64 的 Python 3.11 使用附带的纯 Python 版 PyYAML。

Mac tests use macOS 15. The 11.0 deployment target has not been tested on that minimum OS. These builds have no Apple Developer ID signature or notarization. Linux requires glibc. The Windows ARM64 package includes a pure Python PyYAML wheel for Python 3.11.
