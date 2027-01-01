"""Package the common UI without changing the native engine or the ledger version."""
from zipfile import ZIP_DEFLATED, ZipInfo
from wheel.wheelfile import WheelFile


def pack(source, destination, root):
    tag = source.stem.split("-")[-1]
    target = destination / f"tanvil-1.1.17-3-cp311-abi3-{tag}.whl"
    assert not target.exists()
    with WheelFile(source) as original, WheelFile(target, "w") as out:
        for name in sorted(original.namelist()):
            if name.endswith("/RECORD"):
                continue
            data = original.read(name)
            if name.endswith("/WHEEL"):
                assert f"Tag: cp311-abi3-{tag}\n".encode() in data
                data = data.removesuffix(b"Build: 2\n") + b"Build: 3\n"
            elif name.endswith("/METADATA"):
                data = data.replace(b"1.1.17 \xc2\xb7 build 2", b"1.1.17 \xc2\xb7 build 3")
            elif name == "tanvil/_ui_assets/app.js":
                data = (root / name).read_bytes()
            elif name.startswith("tanvil/") and not name.endswith((".so", ".pyd")):
                assert data == (root / name).read_bytes(), name
            entry = ZipInfo(name, (2000, 1, 1, 0, 0, 0))
            entry.create_system = 3
            entry.external_attr = (0o100755 if name.endswith((".so", ".pyd")) else 0o100644) << 16
            out.writestr(entry, data, compress_type=ZIP_DEFLATED)
    return target
