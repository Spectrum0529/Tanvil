"""Execute the two identical tutorial sets in one clean Unicode directory."""
import hashlib, contextlib, io, json, math, re, subprocess, sys, threading, urllib.request
from pathlib import Path
import duckdb
import tanvil as tv
from tanvil._ui_data import Dashboard, _catalog, _decode
from tanvil.ui_server import create_server
from tanvil._workspace import Workspace, _workspace_lock

src = Path(sys.argv[1])
def blocks(text):
    return re.findall(r"\x60{3}([a-z]+)\n([\s\S]+?)\n\x60{3}",text)
en,zh = (src/"README.md").read_text("utf8").split("## 简体中文")
assert blocks(en)==blocks(zh)
demo,study,bars,risk = [v for k,v in blocks(en) if k=="python"]
assert Path("demo.py").read_text("utf8").strip() == demo
assert Path("study.py").read_text("utf8").strip() == study
csv, = [v for k,v in blocks(en) if k=="csv"]
reference, = [v for k,v in blocks(en) if k=="text"]
def run(code):
    with contextlib.redirect_stdout(io.StringIO()) as output:
        exec(compile(code,"<public tutorial>","exec"),{"__name__":"__main__"})
    return output.getvalue().strip()
def script(name):
    return subprocess.check_output([sys.executable, "-I", "-B", name], text=True).strip()
def count(folder):
    return Workspace(folder).info()["research_trials"]["count"]
assert script("demo.py")==reference and count("tanvil-demo")==2
variation = run(demo.replace('"momentum(10)", "top_pct": 10','"momentum(10)", "top_pct": 20'))
assert variation.splitlines()[1]=="momentum(10) +85.85% 6.22%" and count("tanvil-demo")==3
walk = script("study.py")
assert walk.splitlines()==["Folds 3","OOS +43.59%","Residual 0"]
root = Path("tanvil-study")
assert b"tanvil-provenance" in (root/"reports/walk.html").read_bytes()
assert json.loads((root/"diagnostics/momentum.json").read_bytes())["kind"]
Path("bars.csv").write_text(csv+"\n",encoding="ascii")
assert run(bars)=="2 2" and run(risk)=="2.45 -1.61"
duckdb.sql("COPY (SELECT * FROM read_csv_auto('bars.csv')) TO 'bars.parquet' (FORMAT PARQUET)")
assert tv.load("bars.parquet",price_mode="raw",synthetic=True).dataset_sha256 == tv.load("bars.csv",price_mode="raw",synthetic=True).dataset_sha256
ws = Workspace(Path("行情 É").absolute(),allow_read=[Path.cwd()])
with _workspace_lock(ws.root,create=True):
    m = ws.load(Path("bars.csv").absolute(),synthetic=True)
    assert ws.load(dataset_sha256=m.dataset_sha256).dataset_sha256==m.dataset_sha256
    assert ws.load(Path("bars.csv").absolute(),synthetic=True).dataset_sha256==m.dataset_sha256
files = list(ws.root.glob("*.parquet"))
assert len(files)==1 and files[0].stat().st_nlink==1
dash = Dashboard(Workspace(root))
overview=dash.overview()
assert overview["screens_count"]==overview["reports_count"]==1
cohort, = [x for x in overview["cohorts"] if x["scope"]=="full"]
assert cohort["count"]==10
audit=dash.audit({k:cohort[k] for k in ("dataset_sha256","universe_mask_hash","price_mode","scope","start_day","end_day")})
dsr,pbo = audit["dsr"]["dsr"],audit["pbo"]["pbo"]
assert math.isclose(dsr,0.9999997139182751,rel_tol=1e-12) and math.isclose(pbo,1/252,rel_tol=1e-12)
opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
for attempt in range(2):
    with create_server(root) as server:
        thread=threading.Thread(target=server.serve_forever,daemon=True)
        thread.start()
        try:
            for asset in ("index.html","app.js","i18n.js","style.css","factors.js"):
                url="http://127.0.0.1:"+str(server.server_port)+("/" if asset=="index.html" else "/assets/"+asset)
                with opener.open(url,timeout=20) as response:
                    assert response.read()==(src/"tanvil/_ui_assets"/asset).read_bytes()
        finally:
            server.shutdown()
            thread.join()
with _catalog(dash.workspace.root) as db:
    rows = db.execute("SELECT * FROM research_trials WHERE scope='full' ORDER BY rowid")
    hashes = [hashlib.sha256(_decode(r)["returns_bytes"]).hexdigest() for r in rows]
assert len(hashes)==10
assert hashlib.sha256("".join(hashes).encode()).hexdigest()=="b3f12498535c443607f7b8cd15dbb8ed6ad657be3ae0c604b0572dd7ec4fa185"
metrics = audit["dsr"]
assert metrics["verified"] and metrics["audit_tier"]=="VERIFIED_CAUSAL"
assert metrics["warnings"]==["synthetic_market","screening_not_in_trial_count"]
assert not metrics["degraded_by_compression"] and metrics["n_degenerate_excluded"]==0
assert math.isclose(metrics["n_eff"],1.359512638012236,rel_tol=1e-12)
