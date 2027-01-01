"""Build once per native host and exercise the installed wheel in two fresh environments."""
import hashlib
import json
import os
import platform
import re
import runpy
import subprocess
import sys
import sysconfig
import traceback
from pathlib import Path

scripts = Path(__file__).resolve().parent
root = scripts.parents[1]
flags = ["-I", "-B", "-X", "utf8"]
stage = "host"


def notice(message):
    print("::notice::" + message, flush=True)


def run(label, *argv, cwd=root, data=b""):
    # Publish only controlled diagnostics, never raw subprocess output or workspace files.
    global stage
    stage = label
    proc = subprocess.run(argv, cwd=cwd, input=data, capture_output=True)
    if proc.returncode:
        output = (proc.stderr + proc.stdout).decode("utf-8", "replace")
        frames = re.findall(r'[/\\]([a-z_]+\.py)", line (\d+)', output)
        locations = [name + "@" + line for name, line in frames if name in
                     {"installed.py", "ledger.py", "math_check.py", "tutorial.py", "browser.py"}]
        errors = re.findall(r"^(AssertionError|ImportError|OSError|ValueError|RuntimeError|"
                            r"ModuleNotFoundError|TypeError|KeyError|PermissionError|"
                            r"selenium\.common\.exceptions\.[A-Za-z]+)\b", output, re.M)
        hints = [key for key in ("No matching distribution", "failed to run custom build",
                                  "linking with", "could not compile", "Library not loaded",
                                  "DLL load failed", "failed to get", "could not find",
                                  "not installed", "is not supported", "failed to build")
                 if key in output]
        counts = re.findall(r"^View counts \d+ \d+ \d+ \d+$", output, re.M)
        print("::error::", label, proc.returncode, *locations[-3:], *errors[-1:], *hints, *counts, flush=True)
        raise SystemExit(1)
    return proc.stdout


def check_host(host):
    system, arch, tag = {
        "aarch64-apple-darwin": ("darwin", "arm64", "macosx_11_0_arm64"),
        "x86_64-apple-darwin": ("darwin", "x86_64", "macosx_11_0_x86_64"),
        "x86_64-unknown-linux-gnu": ("linux", "x86_64", "manylinux_2_34_x86_64"),
        "x86_64-pc-windows-msvc": ("win32", "amd64", "win_amd64"),
        "aarch64-unknown-linux-gnu": ("linux", "aarch64", "manylinux_2_28_aarch64"),
        "aarch64-pc-windows-msvc": ("win32", "arm64", "win_arm64"),
    }[host]
    assert sys.platform == system and platform.machine().lower() == arch
    assert os.environ["RUNNER_ARCH"] == ("X64" if arch in ("x86_64", "amd64") else "ARM64")
    assert sys.version_info[:2] == (3, 12) and sys.flags.isolated
    if system == "darwin":
        assert run("native process", "sysctl", "-in", "sysctl.proc_translated").strip() in (b"", b"0")
        assert (run("CPU", "sysctl", "-in", "hw.optional.arm64").strip() == b"1") == (arch == "arm64")
        os.environ["MACOSX_DEPLOYMENT_TARGET"] = "11.0"
    if system == "win32":
        assert sysconfig.get_platform().lower() == "win-" + arch
    return tag


def rust(toolchain):
    run("toolchain", "rustup", "toolchain", "install", toolchain, "--profile", "minimal", "--no-self-update")
    version = run("rustc", "rustc", "-vV").decode()
    assert version.startswith("rustc 1.85.1 ") and "host: " + toolchain[7:] in version
    manifest = ["--locked", "--manifest-path", "engine/Cargo.toml"]
    run("locked dependencies", "cargo", "fetch", *manifest)
    for mode, extra in [("debug", []), ("release", ["--release"])]:
        log = run(mode, "cargo", "test", "--offline", *manifest, *extra)
        assert sum(map(int, re.findall(rb"test result: ok\. (\d+) passed", log))) == 42
    notice("Native " + toolchain + " | Rust debug 42/42 | release 42/42")


def build(work, tag, host):
    binary = tag in ("win_amd64", "manylinux_2_34_x86_64")
    packages = [] if binary else ["maturin==1.17.3"]
    if not binary and os.name != "nt":
        packages.append("ziglang==0.15.2")
    run("packaging", sys.executable, *flags, "-m", "pip", "install", "--only-binary=:all:", "wheel==0.48.0", *packages)
    if binary:
        source, = (root / "wheels").glob(f"*-2-cp311-abi3-{tag}.whl")
    else:
        cargo = Path(os.environ.get("CARGO_HOME", Path.home() / ".cargo"))
        # Give compiler source paths the same names on clean builds.
        prefix = Path(r"build\win\cargo" if os.name == "nt" else "/build/cargo")
        os.environ["RUSTFLAGS"] = f"--remap-path-prefix={cargo}={prefix} --remap-path-prefix={root}=/build/src"
        if os.name == "nt":
            os.environ["_LINK_"] = "/DEBUG:NONE /Brepro"
            extra = []
        else:
            import ziglang
            os.environ["PATH"] = str(Path(ziglang.__file__).parent) + os.pathsep + os.environ["PATH"]
            extra = ["--zig"]
            if sys.platform == "linux":
                extra.extend(["--compatibility", "manylinux_2_28"])
        run("build", "maturin", "build", "--offline", "--locked", "--release", "--strip",
            "--target", host, *extra, "-o", work / "raw")
        source, = (work / "raw").glob(f"*-cp311-abi3-{tag}.whl")
    wheel = runpy.run_path(str(scripts / "pack.py"))["pack"](source, work, root)
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    (work / "digest").write_text(digest)
    js = hashlib.sha256((root / "tanvil/_ui_assets/app.js").read_bytes()).hexdigest()
    notice("Built " + tag + " | SHA256 " + digest + " | JS " + js)


def install(work, version, wheel):
    interpreter = os.environ["PY311"] if version == "311" else sys.executable
    venv = work / version
    run("venv", interpreter, *flags, "-m", "venv", venv)
    exe = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    pip = [exe, *flags, "-m", "pip", "--isolated"]
    numpy = "2.4.6" if version == "311" else "2.5.5"
    extra = []
    if sys.platform == "win32" and platform.machine().lower() == "arm64" and version == "311":
        os.environ["PYYAML_FORCE_LIBYAML"] = "0"
        extra = ["--no-binary=pyyaml", "pyyaml==6.0.5"]
    run("dependencies " + version, *pip, "install", "--only-binary=:all:", *extra,
        "numpy==" + numpy, "duckdb==2.0.1", "optuna==5.1.0", wheel)
    run("pip check", *pip, "check")
    return exe


def exercise(exe, wheel, digest, version, folder):
    folder.mkdir()
    py = [exe, *flags]
    cli = exe.with_name("tanvil.exe" if os.name == "nt" else "tanvil")
    info = json.loads(run("installed", *py, scripts / "installed.py", wheel, root, cwd=folder))
    assert info["sha256"] == digest and info["machine"].lower() == platform.machine().lower()
    assert info["python"].startswith("3." + version[1:] + ".") and info["os"] == sys.platform
    if sys.platform == "darwin":
        so, = exe.parents[1].glob("lib/python*/site-packages/tanvil/_engine*.so")
        assert run("Mach-O", "lipo", "-archs", so).decode().strip() == platform.machine()
        commands = run("load commands", "otool", "-l", so)
        assert b"minos 11.0" in commands and b"LC_RPATH" not in commands
        if platform.machine() == "arm64" or b"LC_CODE_SIGNATURE" in commands:
            run("signature", "codesign", "--verify", "--strict", so)
    run("SVD", *py, scripts / "math_check.py", cwd=folder)
    run("ledger", *py, scripts / "ledger.py", cwd=folder)
    run("tutorial", *py, scripts / "tutorial.py", root, cwd=folder)
    info_cli = run("CLI", cli, "info", "--workspace", "tanvil-demo", cwd=folder)
    assert json.loads(info_cli)["research_trials"]["count"] == 3
    frame = run("MCP", cli, "mcp", "--workspace", "tanvil-study", cwd=folder,
                data=b'{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}' + b"\n")
    assert frame.count(b"\n") == 1 and len(frame) <= 49152
    assert len(json.loads(frame)["result"]["tools"]) == 24
    assert json.loads(run("recheck", *py, scripts / "installed.py", wheel, root, cwd=folder)) == info
    notice("CPython " + info["python"] + " | SHA256 " + digest + " | Engine " + info["engine"] +
           " | ledgers 6 | residuals 0 | return series 10 | tolerance 1e-12 | tutorials 4 | UI starts 2 | CLI | MCP 24")


def main(action, host, *browsers):
    tag = check_host(host)
    work = Path(os.environ["RUNNER_TEMP"]).resolve() / "native"
    toolchain = "1.85.1-" + host
    os.environ.update(RUSTUP_TOOLCHAIN=toolchain, PYO3_PYTHON=sys.executable,
                      CARGO_TARGET_DIR=str(work / "target"), CARGO_BUILD_JOBS="3")
    if action == "rust":
        work.mkdir()
        rust(toolchain)
    elif action == "wheel":
        build(work, tag, host)
    elif action == "browsers":
        assert browsers and os.environ["HOST_KIND"] == "github-hosted"
        if "Safari" in browsers:
            run("Safari automation", "sudo", "-n", "/usr/bin/safaridriver", "--enable")
        for version in ("311", "312"):
            exe = work / version / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            run("Selenium", exe, *flags, "-m", "pip", "--isolated", "install",
                "--only-binary=:all:", "selenium==4.55.0")
            run("pip check", exe, *flags, "-m", "pip", "check")
            for name in browsers:
                output = run(name + " " + version, exe, *flags, scripts / "browser.py", name,
                             cwd=work / version / "双语 研究 É")
                number = re.search(rb"(?m)^\d+(?:\.\d+)+", output).group().decode()
                notice(f"Browser {name} {number} | Python {version} | UI 3 | curves | audit | language | report | diagnostics | reload | origin")
    else:
        assert action in ("311", "312")
        wheel, = work.glob("*.whl")
        digest = (work / "digest").read_text()
        assert hashlib.sha256(wheel.read_bytes()).hexdigest() == digest
        exe = install(work, action, wheel)
        exercise(exe, wheel, digest, action, work / action / "双语 研究 É")


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Assertions required")
    try:
        main(*sys.argv[1:])
    except Exception as error:
        line = [f.lineno for f in traceback.extract_tb(error.__traceback__) if f.filename == __file__][-1]
        print("::error::", stage, "line", line, type(error).__name__, flush=True)
        raise SystemExit(1) from None
