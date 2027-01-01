"""Run with python -I -B in the test venv, never with the source on sys.path."""
import sys
from pathlib import Path
import tanvil as tv

assert __debug__ and sys.flags.isolated
assert not {"numpy","duckdb","pandas","polars","tanvil._engine","importlib.metadata","sqlite3"} & sys.modules.keys()
assert len(tv.__all__) == 37 and tv.__version__ == "1.1.17"
assert not {"numpy","duckdb","sqlite3","tanvil._engine"} & sys.modules.keys()
from tanvil import _engine
import hashlib, json, platform, zipfile
from importlib.metadata import version

wheel, root = map(Path,sys.argv[1:3])
folder = Path(tv.__file__).parent
assert folder.parent.name == "site-packages" and folder.is_relative_to(Path(sys.prefix))
assert Path(_engine.__file__).parent == folder and _engine.__version__ == tv.__version__ == version("tanvil")
assert len(_engine.effective_rules({})) == 51 and all(getattr(tv,k) is not None for k in tv.__all__)
with zipfile.ZipFile(wheel) as z:
    assert not z.testzip()
    for n in z.namelist():
        if not n.endswith(("/RECORD","/")):
            assert (folder.parent/n).read_bytes() == z.read(n), n
        if n.startswith("tanvil/") and not n.endswith((".pyd",".so","/")):
            assert (root/n).read_bytes() == z.read(n), n
print(json.dumps(dict(python=platform.python_version(),machine=platform.machine(),os=sys.platform,
    exports=len(tv.__all__),rules=len(_engine.effective_rules({})),wheel=wheel.name,
    sha256=hashlib.sha256(wheel.read_bytes()).hexdigest(),engine=hashlib.sha256(Path(_engine.__file__).read_bytes()).hexdigest())))
