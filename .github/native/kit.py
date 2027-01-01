"""Recreate the shipped ZIP from its public sources. Only the engine travels between runners."""
import io
import re
from pathlib import Path
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED

titles = {
    "manylinux_2_28_aarch64": "Linux · ARM64 · glibc 2.28+",
    "manylinux_2_34_x86_64": "Linux · x64 · glibc 2.34+",
    "macosx_11_0_arm64": "macOS · Apple Silicon (arm64)",
    "macosx_11_0_x86_64": "macOS · Intel (x86_64)",
    "win_arm64": "Windows · ARM64",
    "win_amd64": "Windows · x64",
}


def yaml_bytes(source):
    # Preserve the original PyYAML 6.0.5 wheel's ZIP metadata, including its file order.
    buf = io.BytesIO()
    with ZipFile(source) as original, ZipFile(buf, "w") as out:
        for entry in original.infolist():
            name = entry.filename
            data = original.read(name)
            if name.endswith(".py"):
                entry.date_time = (2026, 12, 14, 23, 41, 6)
            else:
                second = 16 if name.endswith(("/WHEEL", "/RECORD")) else 14
                entry.date_time = (2027, 1, 1, 8, 14, second)
            out.writestr(entry, data)
    return buf.getvalue()


def bundle(root, wheel, digest, archive):
    tag = wheel.stem.split("-")[-1]
    win = tag.startswith("win")
    doc = Path(__file__).with_name("README.in").read_text("utf8").format(
        title=titles[tag], wheel=wheel.name, digest=digest,
        terminal="PowerShell" if win else "Terminal", shell="powershell" if win else "sh",
        creator="python" if win else "python3.12",
        py=r".\.venv\Scripts\python.exe" if win else ".venv/bin/python",
        cli=r".\.venv\Scripts\tanvil.exe" if win else ".venv/bin/tanvil",
        zh="请先用 python --version 检查当前版本。" if win else "如使用 3.11，请将下面的 python3.12 换为 python3.11。",
        en="Check your version with python --version." if win else "For 3.11, replace python3.12 with python3.11.")
    en, zh = (root / "README.md").read_text("utf8").split("## 简体中文")
    en = en[en.index("### Tutorial"):en.index("### Build and contribute")]
    zh = zh[zh.index("### 使用教程"):zh.index("### 从源码构建")]
    tutorial = "# Tanvil 1.1.17 · UI 3\n\n## English\n\n" + en + "\n## 简体中文\n\n" + zh
    tutorial = re.sub(r"\[([^\]]+)\]\(tanvil/[^)]+\)", r"\1", tutorial.replace("| Linux |", "| macOS / Linux |"))
    demo, study, _, _ = re.findall(r"\x60{3}python\n(.*?)\n\x60{3}", en, re.S)
    files = {n: (root / n).read_bytes() for n in ("LICENSE", "THIRD_PARTY_NOTICES.txt")}
    files[wheel.name] = wheel.read_bytes()
    requirements = f"""--only-binary=:all:
./{wheel.name}
numpy==2.4.6 ; python_version == '3.11'
numpy==2.5.5 ; python_version == '3.12'
duckdb==2.0.1
optuna==5.1.0
"""
    if tag == "win_arm64":
        name = "pyyaml-6.0.5-py3-none-any.whl"
        files[name] = yaml_bytes(wheel.parent / name)
        requirements += f"./{name} ; python_version == '3.11'\n"
        doc += "\n仅 Python 3.11 会安装附带的纯 Python 版 PyYAML。Only Python 3.11 uses the included pure Python build of PyYAML.\n"
    if tag.startswith("macosx"):
        doc += ("\n运行环境为 macOS 15，安装包的最低部署目标为 11.0。最低系统版本未经实测。\n"
                "The native test environment uses macOS 15. The wheel targets macOS 11.0 and later.\n")
    for name, text in (("demo.py", demo), ("study.py", study), ("requirements.txt", requirements),
                       ("TUTORIAL.md", tutorial), ("README.md", doc)):
        files[name] = (text.strip() + "\n").encode()
    with ZipFile(archive, "x") as z:
        for name, data in sorted(files.items()):
            entry = ZipInfo(name, (2000, 1, 1, 0, 0, 0))
            entry.create_system = 3
            entry.external_attr = 0o100644 << 16
            z.writestr(entry, data, compress_type=ZIP_DEFLATED)
