"""Verify delivery hashes and exercise each archive in two fresh native environments."""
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
from zipfile import ZipFile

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
        counts = re.findall(r"^View counts \d+ \d+ \d+ \d+$|\bLNK\d{4}\b", output, re.M)[:3]
        print("::error::", label, proc.returncode, *locations[-3:], *errors[-1:], *hints, *counts, flush=True)
        raise SystemExit(1)
    return proc.stdout


targets = {
    "aarch64-apple-darwin": ("darwin", "arm64", "macosx_11_0_arm64"),
    "x86_64-apple-darwin": ("darwin", "x86_64", "macosx_11_0_x86_64"),
    "x86_64-unknown-linux-gnu": ("linux", "x86_64", "manylinux_2_34_x86_64"),
    "x86_64-pc-windows-msvc": ("win32", "amd64", "win_amd64"),
    "aarch64-unknown-linux-gnu": ("linux", "aarch64", "manylinux_2_28_aarch64"),
    "aarch64-pc-windows-msvc": ("win32", "arm64", "win_arm64"),
}


def check_host(host):
    system, arch, _ = targets[host]
    assert sys.platform == system and platform.machine().lower() == arch
    assert os.environ["RUNNER_ARCH"] == ("X64" if arch in ("x86_64", "amd64") else "ARM64")
    assert sys.version_info[:2] == (3, 12) and sys.flags.isolated
    if system == "darwin":
        assert run("native process", "sysctl", "-in", "sysctl.proc_translated").strip() in (b"", b"0")
        assert (run("CPU", "sysctl", "-in", "hw.optional.arm64").strip() == b"1") == (arch == "arm64")
        os.environ["MACOSX_DEPLOYMENT_TARGET"] = "11.0"
    if system == "win32":
        assert sysconfig.get_platform().lower() == "win-" + arch


def rust(toolchain, target=None):
    run("toolchain", "rustup", "toolchain", "install", toolchain, "--profile", "minimal", "--no-self-update")
    version = run("rustc", "rustc", "-vV").decode()
    assert version.startswith("rustc 1.85.1 ") and "host: " + toolchain[7:] in version
    manifest = ["--locked", "--manifest-path", "engine/Cargo.toml"]
    run("locked dependencies", "cargo", "fetch", *manifest)
    if target:
        run("target", "rustup", "target", "add", target)
        return
    for mode, extra in [("debug", []), ("release", ["--release"])]:
        log = run(mode, "cargo", "test", "--offline", *manifest, *extra)
        assert sum(map(int, re.findall(rb"test result: ok\. (\d+) passed", log))) == 42
    notice("Native " + toolchain + " | Rust debug 42/42 | release 42/42")


def arm_linker(work):
    # Use the target libraries and linker from the same public MSVC 14.51 release.
    from urllib.request import urlopen
    parts = (
        ("Tools.HostX64.TargetX64", "bin/Hostx64/x64", "1a3f7ee8-40b3-467a-bca3-18a23a5e9a6c",
         "86451403ada42c612d0eb773e479879e37b0e1ef45a6e406ad1b335805dec6fd"),
        ("CRT.ARM64.Store", "lib/arm64", "16ac3a9f-21a9-4b80-a1cb-097bd79ea455",
         "904230c4a5c5d34b84c9c962f9435a8909cdaa2d0ebe3d0c55472de4e45db081"))
    for part, folder, release, digest in parts:
        url = f"https://download.visualstudio.microsoft.com/download/pr/{release}/{digest}/Microsoft.VC.14.51.{part}.base.vsix"
        package = work / (part + ".vsix")
        with urlopen(url, timeout=120) as response:
            package.write_bytes(response.read())
        checked(package, digest)
        with ZipFile(package) as z:
            for name in z.namelist():
                if name.rpartition("/")[0].endswith("/" + folder) and name.endswith((".exe", ".dll", ".lib")):
                    (work / Path(name).name).write_bytes(z.read(name))
    os.environ["CARGO_TARGET_AARCH64_PC_WINDOWS_MSVC_LINKER"] = str(work / "link.exe")
    os.environ["RUSTFLAGS"] += f" -Lnative={work}"


def mac_release_id(binary, tag):
    # Zig derives LC_UUID before it strips host-specific debug paths.
    # Preserve the original release ID and sign its first page with Zig's ad hoc layout.
    import struct
    ids = {"macosx_11_0_arm64": "17a501e77c173af595a5d4df548c95ab",
           "macosx_11_0_x86_64": "52f586f92172353ebaaa58a39255d1a7"}
    data = bytearray(binary)
    offset = 32
    for _ in range(struct.unpack_from("<I", data, 16)[0]):
        cmd, size = struct.unpack_from("<II", data, offset)
        if cmd == 0x1b:  # LC_UUID
            assert size == 24 and offset + size <= 4096
            data[offset+8:offset+24] = bytes.fromhex(ids[tag])
        elif cmd == 0x1d:  # LC_CODE_SIGNATURE, single ad hoc CodeDirectory only
            start, length = struct.unpack_from("<II", data, offset+8)
            magic, total, count, slot, index = struct.unpack_from(">5I", data, start)
            assert (magic, total, count, slot) == (0xfade0cc0, length, 1, 0)
            directory = start + index
            magic, _, _, flags, hashes = struct.unpack_from(">5I", data, directory)
            assert (magic, flags) == (0xfade0c02, 0x20002) and data[directory+36:directory+40] == bytes((32, 2, 0, 12))
            first = directory + hashes
            data[first:first+32] = hashlib.sha256(data[:4096]).digest()
        offset += size
    return data


def windows_summary(data):
    stamp = data[264:268]
    code = data[:2986104] + bytes(32) + data[2986136:]
    print("::error::Binary", len(data), data.count(stamp),
          hashlib.sha256(code.replace(stamp, bytes(4))).hexdigest(),
          *(hashlib.sha256(data[a:b]).hexdigest()[:10] for a, b in zip(
            (1024, 2869760, 2986136, 3356952), (2869760, 2985152, 3356944, len(data)))), flush=True)


def checked(path, expected):
    data = path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if digest != expected:
        print("::error::Digest mismatch", path.suffix or "engine", digest, flush=True)
        if data[:2] == b"MZ":
            windows_summary(data)
        raise SystemExit(1)
    return digest


def build(work, tag, host, cross, expected):
    engine_hash, wheel_hash, kit_hash = expected
    cache = root / "verified-engine"
    binary = tag in ("win_amd64", "manylinux_2_34_x86_64")
    packages = [] if binary else ["maturin==1.17.3"]
    if not binary and os.name != "nt":
        packages.append("ziglang==0.15.2")
    run("packaging", sys.executable, *flags, "-m", "pip", "install", "--only-binary=:all:", "wheel==0.48.0", *packages)
    engine = None
    if binary:
        source, = (root / "wheels").glob(f"*-2-cp311-abi3-{tag}.whl")
    else:
        cargo = Path(os.environ.get("CARGO_HOME", Path.home() / ".cargo"))
        prefix = Path(r"build\win\cargo" if os.name == "nt" else "/build/cargo")
        os.environ["RUSTFLAGS"] = f"--remap-path-prefix={cargo}={prefix} --remap-path-prefix={root}=/build/src"
        if os.name == "nt":
            if cross:
                arm_linker(work)
            os.environ["_LINK_"] = "/DEBUG:NONE /Brepro"
            extra = []
        else:
            import ziglang
            zig = Path(ziglang.__file__).parent
            os.environ["ZIG_EXECUTABLE"] = str(zig / "zig")
            os.environ["PATH"] = str(zig) + os.pathsep + os.environ["PATH"]
            extra = ["--zig"]
            if "linux" in host:
                extra.extend(["--compatibility", "manylinux_2_28"])
        run("build", "maturin", "build", "--offline", "--locked", "--release", "--strip",
            "--target", host, *extra, "-o", work / "raw")
        source, = (work / "raw").glob(f"*-cp311-abi3-{tag}.whl")
        if cross:
            with ZipFile(source) as z:
                module, = (n for n in z.namelist() if n.endswith((".so", ".pyd")))
                data = z.read(module)
            cache.write_bytes(mac_release_id(data, tag) if "darwin" in host else data)
            notice("Compiled " + tag + " | SHA256 " + checked(cache, engine_hash))
            return
        checked(cache, engine_hash)
        engine = cache.read_bytes()
    wheel = runpy.run_path(str(scripts / "pack.py"))["pack"](source, work, root, engine)
    digest = checked(wheel, wheel_hash)
    if tag == "win_arm64":
        os.environ["PYYAML_FORCE_LIBYAML"] = "0"
        run("PyYAML", sys.executable, *flags, "-m", "pip", "wheel", "--no-deps", "--no-binary=pyyaml",
            "--no-cache-dir", "pyyaml==6.0.5", "-w", work)
    archive = work / "kit.zip"
    runpy.run_path(str(scripts / "kit.py"))["bundle"](root, wheel, digest, archive)
    notice("Delivery " + tag + " | ZIP " + checked(archive, kit_hash))
    js = hashlib.sha256((root / "tanvil/_ui_assets/app.js").read_bytes()).hexdigest()
    notice("Built " + tag + " | SHA256 " + digest + " | JS " + js)


def install(work, version, folder, expected):
    interpreter = os.environ["PY311"] if version == "311" else sys.executable
    venv = work / version
    run("venv", interpreter, *flags, "-m", "venv", venv)
    exe = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    archive = work / "kit.zip"
    checked(archive, expected[2])
    with ZipFile(archive) as z:
        z.extractall(folder)
    wheel, = folder.glob("tanvil-*.whl")
    checked(wheel, expected[1])
    pip = [exe, *flags, "-m", "pip", "--isolated"]
    run("dependencies " + version, *pip, "install", "-r", "requirements.txt", cwd=folder)
    run("pip check", *pip, "check")
    return exe, wheel


def exercise(exe, wheel, digest, version, folder):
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
    work = Path(os.environ["RUNNER_TEMP"]).resolve() / "native"
    cross = action == "cross"
    builder = "x86_64-pc-windows-msvc" if os.name == "nt" else "x86_64-unknown-linux-gnu"
    check_host(builder if cross else host)
    tag = targets[host][2]
    expected, = [line.split()[1:] for line in (scripts / "SHA256SUMS").read_text().splitlines()
                 if line.startswith(tag + " ")]
    toolchain = "1.85.1-" + (builder if cross else host)
    os.environ.update(RUSTUP_TOOLCHAIN=toolchain, CARGO_TARGET_DIR=str(work / "target"), CARGO_BUILD_JOBS="3")
    if not cross:
        os.environ["PYO3_PYTHON"] = sys.executable
    if cross:
        work.mkdir()
        os.environ["PYO3_CROSS_PYTHON_VERSION"] = "3.11"
        if "darwin" in host:
            os.environ["MACOSX_DEPLOYMENT_TARGET"] = "11.0"
        rust(toolchain, host)
        build(work, tag, host, True, expected)
    elif action == "rust":
        work.mkdir()
        rust(toolchain)
    elif action == "wheel":
        build(work, tag, host, False, expected)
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
        folder = work / action / "双语 研究 É"
        exe, wheel = install(work, action, folder, expected)
        exercise(exe, wheel, expected[1], action, folder)


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Assertions required")
    try:
        main(*sys.argv[1:])
    except Exception as error:
        line = [f.lineno for f in traceback.extract_tb(error.__traceback__) if f.filename == __file__][-1]
        print("::error::", stage, "line", line, type(error).__name__, flush=True)
        raise SystemExit(1) from None
