"""Compare Safari's local requests using Tanvil's response policy and unchanged POST handler."""
import os
from pathlib import Path
from secrets import token_urlsafe
import sys
import threading
from types import SimpleNamespace

from selenium import webdriver
from selenium.webdriver.safari.service import Service

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tanvil.ui_server import _Handler, _Server


class Fixture(_Handler):
    def do_GET(self):
        self._respond(200, b"<!doctype html><title>Local test</title>", "text/html")

    def send_response(self, code, message=None):
        if self.command == "POST":
            origin = "http://127.0.0.1:" + str(self.server.server_port)
            value = self.headers.get("Origin")
            category = "local" if value == origin else "null" if value == "null" else "absent" if value is None else "other"
            self.server.observation = (int(code), category, "Referer" in self.headers)
        super().send_response(code, message)


def probe(browser, server, mode):
    server.observation = None
    status = browser.execute_async_script("""
        const [token, mode, done] = arguments;
        const options = {method: 'POST', cache: 'no-store', mode: 'same-origin',
            headers: {'Content-Type': 'application/json', 'X-Tanvil-Token': token},
            body: JSON.stringify({trial_ids: ['example'], max_points: 1000})};
        if (mode !== 'baseline') {
            options.referrerPolicy = 'same-origin';
            options.referrer = mode === 'empty' ? '' : location.origin + '/';
        }
        fetch('/api/curves', options).then(r => done(r.status), () => done(0));
    """, server.token, mode)
    code, kind, has_referrer = server.observation
    print(f"::notice::Safari HTTP {mode} status {code} origin {kind} referer {int(has_referrer)}", flush=True)
    assert status == code
    return code, has_referrer


def main():
    assert sys.platform == "darwin" and os.environ["HOST_KIND"] == "github-hosted"
    with _Server(("127.0.0.1", 0), Fixture) as server:
        server.token = token_urlsafe(32)
        server.dashboard = SimpleNamespace(curves=lambda **kwargs: {"curves": []})
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with webdriver.Safari(service=Service(executable_path="/usr/bin/safaridriver")) as browser:
                browser.get(f"http://127.0.0.1:{server.server_port}/")
                baseline = probe(browser, server, "baseline")
                empty = probe(browser, server, "empty")
                root = probe(browser, server, "root")
                assert baseline == (200, False)
                assert empty == (200, False) and root[0] == 200
        finally:
            server.shutdown()
            thread.join()


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print("::error::Safari HTTP " + type(error).__name__)
        raise SystemExit(1) from None
