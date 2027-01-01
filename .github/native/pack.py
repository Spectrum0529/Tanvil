"""Pack the common UI with the target's own engine, wheel tag and dependency inventory."""
import json
from zipfile import ZIP_DEFLATED, ZipInfo
from wheel.wheelfile import WheelFile


class DeliveryWheel(WheelFile):
    def writestr(self, name, data, compress_type=None):
        super().writestr(name, data, compress_type)
        # The four cross-built wheels were packed on Windows.
        if name == self.record_path:
            self.getinfo(name).create_system = 0


def pack(source, destination, root, engine=None):
    tag = source.stem.split("-")[-1]
    target = destination / f"tanvil-1.1.17-3-cp311-abi3-{tag}.whl"
    assert not target.exists()
    dist = "tanvil-1.1.17.dist-info/"
    with WheelFile(source) as original:
        files = {n: original.read(n) for n in original.namelist() if n != dist + "RECORD"}
    if dist + "licenses/THIRD_PARTY_NOTICES.txt" not in files:
        # Use the short public description and remove the local Cargo project URI.
        with WheelFile(next((root / "wheels").glob("*win_amd64.whl"))) as public:
            metadata = public.read(dist + "METADATA")
        def requirements(data):
            return sorted(s for s in data.splitlines() if s.startswith((b"Requires-", b"Provides-Extra:")))
        assert requirements(metadata) == requirements(files[dist + "METADATA"])
        files[dist + "METADATA"] = metadata
        files[dist + "licenses/THIRD_PARTY_NOTICES.txt"] = (root / "THIRD_PARTY_NOTICES.txt").read_bytes()
        bom = dist + "sboms/tanvil-engine.cyclonedx.json"
        text = files[bom].decode()
        ref = json.loads(text)["metadata"]["component"]["bom-ref"]
        text = text.replace(ref, "pkg:cargo/tanvil-engine@1.1.17").replace("?download_url=file://.", "")
        assert "file://" not in text
        files[bom] = (json.dumps(json.loads(text), indent=2, sort_keys=True) + "\n").encode()
    files[dist + "METADATA"] = files[dist + "METADATA"].replace(b"1.1.17 \xc2\xb7 build 2", b"1.1.17 \xc2\xb7 build 3")
    wheel = files[dist + "WHEEL"].removesuffix(b"Build: 2\n")
    assert f"Tag: cp311-abi3-{tag}\n".encode() in wheel
    files[dist + "WHEEL"] = wheel + b"Build: 3\n"
    files["tanvil/_ui_assets/app.js"] = (root / "tanvil/_ui_assets/app.js").read_bytes()
    if engine is not None:
        module, = (n for n in files if n.endswith((".so", ".pyd")))
        files[module] = engine
    writer = DeliveryWheel if engine is not None else WheelFile
    with writer(target, "w") as out:
        for name, data in sorted(files.items()):
            entry = ZipInfo(name, (2000, 1, 1, 0, 0, 0))
            entry.create_system = 3
            entry.external_attr = (0o100755 if name.endswith((".so", ".pyd")) else 0o100644) << 16
            out.writestr(entry, data, compress_type=ZIP_DEFLATED)
    return target
