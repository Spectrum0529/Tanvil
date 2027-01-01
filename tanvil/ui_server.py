"""Loopback HTTP transport for the read-only research dashboard."""
import hmac
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
import json
import secrets
import socket
from threading import Lock
from urllib.parse import parse_qsl
import webbrowser

from ._local_json import _finite, _unique


_ASSETS = {
    "/": ("index.html", "text/html"),
    "/assets/style.css": ("style.css", "text/css"),
    "/assets/i18n.js": ("i18n.js", "text/javascript"),
    "/assets/app.js": ("app.js", "text/javascript"),
    "/assets/factors.js": ("factors.js", "text/javascript"),
}
_CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none';")
_FILTERS = {"dataset", "universe", "price_mode", "scope", "start_day", "end_day",
            "audit_tier", "sort", "order", "limit", "offset", "fingerprint", "view_id"}
_COHORT = {"dataset_sha256", "universe_mask_hash", "price_mode", "scope", "start_day", "end_day"}
_AUDIT = {"cohort", "risk_free_rate", "benchmark_sharpe", "prior_trials", "n_blocks", "purge_bars", "embargo_bars",
          "metric", "max_combinations", "seed", "allow_approximate"}


class _Handler(BaseHTTPRequestHandler):
    timeout = 5

    def log_message(self, *args):
        # The bootstrap request line can contain the access token.
        pass

    def _respond(self, status, content, mime="application/json"):
        if mime == "application/json":
            try:
                content = json.dumps(content, ensure_ascii=False, allow_nan=False,
                                     separators=(",", ":")).encode("utf-8", "backslashreplace")
                if getattr(self, "route", None) in ("/api/memory","/api/reviews"):
                    content = content.replace(b"<", b"\\u003c").replace(b">", b"\\u003e").replace(b"&", b"\\u0026")
            except (ValueError, RecursionError):
                status, content = 400, b'{"error":"invalid or non-finite workspace data"}'
        try:
            self.send_response(status)
            self.send_header("Content-Type", mime + "; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", _CSP)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(content)
        except (ConnectionAbortedError, BrokenPipeError, ConnectionResetError):
            self.close_connection = True
            return

    def send_error(self, code, message=None, explain=None):
        # Never echo the request line, including on stdlib protocol errors.
        self._respond(code, {"error": HTTPStatus(code).phrase})
        if self.command == "POST":
            # Closing with unread data can reset a Windows connection before
            # the client sees the error. Finish sending first, then discard a
            # bounded amount in flight, independent of the advertised size.
            try:
                self.connection.shutdown(socket.SHUT_WR)
                self.connection.settimeout(0.05)
                for _ in range(8):
                    if not self.connection.recv(16384):
                        break
            except OSError:
                pass

    def parse_request(self):
        if not super().parse_request():
            return False
        port = self.server.server_port
        hosts = (f"127.0.0.1:{port}", f"localhost:{port}")
        host = self.headers.get_all("Host", [])
        if len(host) != 1 or host[0] not in hosts:
            self.send_error(403)
            return False
        if self.headers.defects:
            self.send_error(400)
            return False
        self.route, _, query = self.path.partition("?")
        if not self.route.startswith("/api/"):
            return True
        origins = self.headers.get_all("Origin", [])
        site = self.headers.get_all("Sec-Fetch-Site")
        if (len(origins) > 1 or origins and origins[0] not in ("http://" + hosts[0], "http://" + hosts[1])
                or site not in (None, ["same-origin"])):
            self.send_error(403)
            return False
        tokens = self.headers.get_all("X-Tanvil-Token", [])
        if (len(tokens) != 1 or not tokens[0].isascii()
                or not hmac.compare_digest(tokens[0], self.server.token)):
            self.send_error(401)
            return False
        try:
            pairs = parse_qsl(query, keep_blank_values=True, errors="strict", max_num_fields=64)
            if any(key.lower() == "token" for key, _ in pairs):
                self.send_error(401)
                return False
            self.query = _unique(pairs)
        except ValueError:
            self.send_error(400)
            return False
        return True

    def do_GET(self):
        from ._ui_data import ReportTooLarge, TrialViewChanged

        if self.route in _ASSETS:
            name, mime = _ASSETS[self.route]
            data = resources.files("tanvil").joinpath("_ui_assets", name).read_bytes()
            return self._respond(200, data, mime)
        dashboard = self.server.dashboard
        try:
            if self.route == "/api/trials":
                if self.query.keys() - _FILTERS:
                    raise ValueError("unknown filter")
                result = dashboard.trials(**self.query)
            elif self.route in ("/api/selections", "/api/reviews", "/api/screens", "/api/screen"):
                result = getattr(dashboard, self.route[5:])(self.query)
            elif self.route == "/api/diagnostic":
                if self.query.keys() != {"path"}:
                    raise ValueError("expected diagnostic path")
                result = dashboard.diagnostic(self.query["path"])
            elif self.route == "/api/diagnostics":
                if self.query:
                    raise ValueError("unexpected query")
                result = dashboard.diagnostics()
            elif self.route == "/api/report":
                if self.query.keys() != {"path"}:
                    raise ValueError("expected report path")
                result = dashboard.report(self.query["path"])
            elif self.route in ("/api/overview", "/api/reports", "/api/memory"):
                if self.query:
                    raise ValueError("unexpected query")
                result = {"/api/overview": dashboard.overview, "/api/reports": dashboard.reports,
                          "/api/memory": dashboard.memory}[self.route]()
            else:
                return self.send_error(404)
        except ReportTooLarge:
            return self.send_error(413)
        except TrialViewChanged as exc:
            return self._respond(409, {"error": str(exc)})
        except (ValueError, RuntimeError, OSError, ArithmeticError, RecursionError) as exc:
            return self._respond(400, {"error": str(exc)})
        self._respond(200, result)

    def do_POST(self):
        lengths = self.headers.get_all("Content-Length", [])
        if ("Transfer-Encoding" in self.headers or len(lengths) != 1
                or not lengths[0].isascii() or not lengths[0].isdecimal()):
            return self.send_error(400)
        digits = lengths[0].lstrip("0") or "0"
        if len(digits) > 5 or int(digits) > 64 << 10:
            return self.send_error(413)
        if self.route not in ("/api/curves", "/api/audit"):
            return self.send_error(404)
        try:
            size = int(digits)
            body = self.rfile.read(size)
            if len(body) != size or self.query:
                raise ValueError("expected a complete JSON request without a query")
            args = json.loads(body.decode("utf-8"), parse_constant=_finite, parse_float=_finite,
                              object_pairs_hook=_unique)
            if not isinstance(args, dict):
                raise ValueError("expected a JSON object")
            if self.route == "/api/curves":
                ids = args.get("trial_ids")
                if (args.keys() - {"trial_ids", "max_points"} or not isinstance(ids, list)
                        or not 1 <= len(ids) <= 8 or not all(isinstance(i, str) for i in ids)):
                    raise ValueError("expected 1..8 trial_ids and optional max_points")
                result = self.server.dashboard.curves(**args)
            else:
                cohort = args.get("cohort")
                if args.keys() - _AUDIT or not isinstance(cohort, dict) or cohort.keys() != _COHORT:
                    raise ValueError("expected one cohort and optional audit parameters")
                if not self.server.audit_lock.acquire(blocking=False):
                    return self.send_error(429)
                try:
                    result = self.server.dashboard.audit(**args)
                finally:
                    self.server.audit_lock.release()
        except (ValueError, RuntimeError, OSError, ArithmeticError, RecursionError) as exc:
            return self._respond(400, {"error": str(exc)})
        self._respond(200, result)


class _Server(ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = False  # Finish in-flight snapshots before exiting.


def create_server(workspace, port=0):
    from ._ui_data import Dashboard
    from ._workspace import Workspace

    if type(port) is not int or not 0 <= port <= 65535:
        raise ValueError("expected port 0..65535")
    dashboard = Dashboard(Workspace(workspace))
    server = _Server(("127.0.0.1", port), _Handler)
    server.dashboard = dashboard
    server.audit_lock = Lock()
    server.token = secrets.token_urlsafe(32)
    return server


def serve(workspace, port=0, no_browser=False):
    with create_server(workspace, port) as server:
        url = f"http://127.0.0.1:{server.server_port}/?token={server.token}"
        print(f"Tanvil ready at {url}", flush=True)
        try:
            if not no_browser:
                try:
                    webbrowser.open(url)
                except (OSError, webbrowser.Error):
                    pass  # The printed URL remains usable.
            server.serve_forever()
        except KeyboardInterrupt:
            pass
