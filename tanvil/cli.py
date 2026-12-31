import argparse
import json
import os


def main(argv=None):
    parser = argparse.ArgumentParser(prog="tanvil")
    commands = parser.add_subparsers(dest="command", required=True)
    sub = commands.add_parser("load")
    sub.add_argument("path")
    sub.add_argument("--workspace")
    sub.add_argument("--synthetic", action="store_true", help="Declare simulated market data")
    sub.add_argument("--option-manifest")
    sub.add_argument("--option-quotes")
    sub.add_argument("--price-mode", choices=("raw", "adjusted"), default="raw")
    sub.add_argument("--dedup", choices=("error", "keep_last"), default="error")
    update = commands.add_parser("sync", help="Reconcile local bars with a registered dataset")
    update.add_argument("--workspace", required=True)
    update.add_argument("--dataset", required=True)
    update.add_argument("source")
    update.add_argument("--on-overlap", choices=("error","keep_new","keep_existing"), default="error")
    update.add_argument("--dedup", choices=("error","keep_last"), default="error")
    for command in (sub, update):
        for flag in ("--max-panel-cells", "--max-import-mb", "--max-input-mb", "--max-files"):
            command.add_argument(flag, type=int)
    memory = commands.add_parser("memory", help="Inspect local research memory")
    actions = memory.add_subparsers(dest="action", required=True)
    for verb in ("status", "digest", "holdouts", "reviews", "audit"):
        op = actions.add_parser(verb)
        op.add_argument("--workspace", required=True)
        if verb == "audit":
            op.add_argument("--dataset", required=True, help="Registered dataset SHA-256")
            op.add_argument("--finding-id", required=True, help="Audit one trial cited by this finding")
            op.add_argument("--evidence-hash", help="Required when the finding cites multiple trials")
            op.add_argument("--n-blocks", type=int, default=10, help="Even PBO block count, 4..16")
            op.add_argument("--previous", help="UTF-8 JSON file containing a previous receipt")
        if verb == "digest":
            op.add_argument("--write", action="store_true", help="Atomically save MEMORY_DIGEST.md")
        if verb == "reviews":
            op.add_argument("--hypothesis-id", help="Show changes for this hypothesis instead of the pending queue")
            op.add_argument("--section", choices=("changes","basis"), help="Read changes or the last verdict's evidence")
            op.add_argument("--limit", type=int, default=20)
            op.add_argument("--offset", type=int, default=0)
            op.add_argument("--view-id", help="Reject a page if the review has changed")
    trials = commands.add_parser("trials",help="Export or recompute current research trials")
    trials.add_argument("action",choices=("export","rerun"))
    trials.add_argument("--workspace",required=True)
    trials.add_argument("path")
    commands.add_parser("info").add_argument("--workspace", required=True)
    mcp = commands.add_parser("mcp", help="Serve local MCP tools over stdio")
    mcp.add_argument("--workspace", required=True)
    mcp.add_argument("--research-only", action="store_true",
                     help="Allow new research evidence but reserve decisions and holdouts for the owner")
    mcp.add_argument("--allow-read", action="append", default=[])
    threads = min(max(1, (os.cpu_count() or 1) // 2), 8)
    mcp.add_argument("--max-threads", type=int, default=threads)
    mcp.add_argument("--max-cache-mb", type=int, default=256)
    ui = commands.add_parser("ui", help="Open the read-only research dashboard on 127.0.0.1")
    ui.add_argument("--workspace", required=True)
    ui.add_argument("--port", type=int, default=0, help="local port (default: automatic)")
    ui.add_argument("--max-threads", type=int, default=threads)
    ui.add_argument("--no-browser", action="store_true", help="print the URL without opening it")
    args = parser.parse_args(argv)
    try:
        if args.command == "ui":
            if not 0 <= args.port <= 65535 or not 1 <= args.max_threads <= 64:
                parser.error("expected --port 0..65535 and --max-threads 1..64")
            os.environ["TANVIL_MAX_THREADS"] = str(args.max_threads)
            from .ui_server import serve
            return serve(args.workspace, args.port, args.no_browser)
        if args.command == "mcp":
            if not 1 <= args.max_threads <= 64 or args.max_cache_mb < 0:
                parser.error("expected --max-threads 1..64 and nonnegative --max-cache-mb")
            os.environ["TANVIL_MAX_THREADS"] = str(args.max_threads)
            from .mcp_server import serve
            return serve(args.workspace, args.allow_read, args.max_cache_mb, research_only=args.research_only)
        if args.command in ("load", "sync"):
            from .data import _input_limits
            limits = _input_limits(args.max_panel_cells, args.max_import_mb, args.max_input_mb, args.max_files)
        if args.command == "sync":
            from ._sync import sync
            change = sync(args.workspace, args.source, dataset_sha256=args.dataset,
                          on_overlap=args.on_overlap, dedup=args.dedup, limits=limits)
            del change["market"]
            print(json.dumps(change, allow_nan=False))
            return
        if args.command == "memory":
            from ._holdout import list_holdouts
            from ._memory import ResearchMemory, _projection
            from ._workspace import Workspace
            ws = Workspace(args.workspace)
            ws.check()
            if args.action == "digest":
                import sys
                text = ResearchMemory(ws.root).render_digest(write=args.write)
                sys.stdout.buffer.write(text.encode("utf-8"))
                return
            if args.action == "audit":
                from ._local_json import read_json
                from .session import Session
                prior = None
                if args.previous is not None:
                    prior = read_json(args.previous,65536)
                    if type(prior) is not dict:
                        raise ValueError("expected a finding audit receipt")
                book = Session(ws.load(dataset_sha256=args.dataset),workspace=ws.root)
                result = book.audit_finding(args.finding_id,evidence_hash=args.evidence_hash,
                                            previous=prior,n_blocks=args.n_blocks)
            elif args.action == "reviews":
                from ._mcp_research import query_memory
                page = dict(limit=args.limit,offset=args.offset,view_id=args.view_id)
                if args.section:
                    page["section"] = args.section
                if args.hypothesis_id is None:
                    result = query_memory(ws,"reviews",**page)
                else:
                    result = query_memory(ws,"review",hypothesis_id=args.hypothesis_id,**page)
            else:
                result = list_holdouts(ws.root) if args.action == "holdouts" else _projection(ws, counts_only=True)
            print(json.dumps(result, allow_nan=False))
            return
        if args.command == "trials":
            from .session import Session
            if args.action=="export":
                doc = Session.export_trials(args.workspace,args.path)
                print(json.dumps(dict(engine_version=doc["engine_version"],trials=len(doc["trials"]),
                                      selections=len(doc["selections"]),sha256=doc["sha256"])))
            else:
                report = Session.rerun_trials(args.workspace,args.path)
                print(json.dumps(report,allow_nan=False))
                if report["errors"]:
                    return 1
            return
        if args.command == "info":
            from ._workspace import Workspace
            print(json.dumps(Workspace(args.workspace).info(), allow_nan=False))
            return
        from .data import load
        chain = args.option_manifest is not None
        if chain != (args.option_quotes is not None):
            parser.error("provide both --option-manifest and --option-quotes")
        market = load(args.path,workspace=args.workspace,price_mode=args.price_mode,dedup=args.dedup,synthetic=args.synthetic,
                      option_manifest=args.option_manifest,option_quotes=args.option_quotes,limits=limits)
        fields = {}
        if market.options is not None:
            fields.update(option_contracts=len(market.options.contracts),option_quotes=market.options.offsets[-1])
        print(json.dumps(dict(**fields,dataset_sha256=market.dataset_sha256, days=len(market.dates),
                              stocks=len(market.symbols), warnings=market.warnings)))
    except (OSError, ValueError, RuntimeError) as exc:
        parser.exit(2, str(exc) + "\n")


if __name__ == "__main__":
    raise SystemExit(main())

