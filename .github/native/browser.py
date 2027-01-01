"""Run the same workbench checks against an installed wheel in real browsers."""
import os
import sys
import threading
from pathlib import Path

from selenium import webdriver
from selenium.common.exceptions import TimeoutException
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from tanvil.ui_server import _Handler, create_server


class Observe(_Handler):
    def send_response(self, code, message=None):
        if self.command == "POST":
            origin = "http://127.0.0.1:" + str(self.server.server_port)
            self.server.posts.append((self.route, code == 200 and self.headers.get("Origin") == origin
                                      and self.headers.get("Referer") in (None, origin + "/")))
        super().send_response(code, message)


def check(browser, url):
    browser.get(url)
    wait = WebDriverWait(browser, 25)

    def element(css):
        return browser.find_element(By.CSS_SELECTOR, css)

    def click(css):
        target = element(css)
        browser.execute_script("arguments[0].scrollIntoView({block:'center'})", target)
        target.click()

    def ready(expression):
        # Keep DOM objects (especially SVG nodes) inside WebKit.
        try:
            return wait.until(lambda b: b.execute_script("return Boolean(" + expression + ")"))
        except TimeoutException:
            counts = browser.execute_script("""
                return ['#ranking input:checked', '#legend button', '#plot svg', '#problem:not([hidden])']
                    .map(s => document.querySelectorAll(s).length)
            """)
            print("View counts", *map(int, counts), flush=True)
            raise

    def language(code):
        click("#langEn" if code == "en" else "#langZh")
        wait.until(lambda b: b.execute_script("return document.documentElement.lang") == code)

    ready("!document.querySelector('#desk').hidden && document.querySelector('#cohort option')"
          " && document.querySelector('#version').textContent.endsWith('UI 3')")
    assert "?" not in browser.current_url
    language("en")
    browser.execute_script("""
        const picker = document.querySelector('#cohort');
        const index = [...picker.options].findIndex(o => o.text.startsWith('full'));
        if (index !== picker.selectedIndex) {
            picker.selectedIndex = index;
            picker.dispatchEvent(new Event('change'));
        }
    """)
    ready("document.querySelectorAll('#ranking input').length === 10")
    ready("document.querySelectorAll('#ranking input:checked').length === 3")
    ready("document.querySelectorAll('#legend button').length === 3")
    click("#clear")
    ready("document.querySelectorAll('#ranking input:checked').length === 0")
    for i in (1, 2):
        click(f"#ranking tr:nth-child({i}) input")
        ready(f"document.querySelectorAll('#ranking input:checked').length === {i}")
        ready(f"document.querySelectorAll('#legend button').length === {i}")
        ready("!document.querySelector('#worst').disabled")
        ready("document.querySelector('#plot svg path')")
    # Both highest-Sharpe paths in the public synthetic study bottom on day 511.
    if element("#latest").is_enabled():
        click("#latest")
    ready("document.querySelector('#cursor').value === '755'")
    click("#worst")
    ready("document.querySelector('#cursor').value === '511'")
    for code in ("zh-CN", "en"):
        language(code)
        assert browser.execute_script("return document.querySelectorAll('#ranking input:checked').length === 2"
                                      " && document.querySelector('#cursor').value === '511'")
    click('[data-page="audit"]')
    click("#run")
    ready("document.querySelectorAll('#scores b').length === 6 && document.querySelector('#hist svg')")
    assert "verified = true" in element("#disclosures").text
    click('[data-page="gallery"]')
    ready("!document.querySelector('#reader').hidden && document.querySelector('#frame').srcdoc.length > 0")
    assert "walk.html" in element("#fileName").text
    click('[data-page="diagnostics"]')
    ready("document.querySelector('#diagnosticView h2')")
    assert "momentum.json" in element("#diagnosticView").text
    language("zh-CN")
    language("en")
    browser.refresh()
    ready("!document.querySelector('#desk').hidden && document.querySelector('#cohort option')")
    assert browser.execute_script("return document.documentElement.lang") == "en"
    assert element("#reportCount").text == "1"


def launch(name):
    if name == "Safari":
        return webdriver.Safari(service=webdriver.SafariService(executable_path="/usr/bin/safaridriver"))
    driver = {"Chrome": "chromedriver", "Firefox": "geckodriver", "Edge": "msedgedriver"}[name]
    folder = os.environ[("GECKO" if name == "Firefox" else name.upper()) + "WEBDRIVER"]
    path = Path(folder) / (driver + (".exe" if os.name == "nt" else ""))
    options = getattr(webdriver, name + "Options")()
    options.add_argument("-headless" if name == "Firefox" else "--headless=new")
    service = getattr(webdriver, name + "Service")(executable_path=str(path))
    return getattr(webdriver, name)(options=options, service=service)


if __name__ == "__main__":
    with launch(sys.argv[1]) as browser:
        if sys.argv[1] != "Safari":
            browser.set_window_size(1350, 860)
        with create_server("tanvil-study") as server:
            server.RequestHandlerClass = Observe
            server.posts = []
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                check(browser, f"http://127.0.0.1:{server.server_port}/?token={server.token}")
                assert all(ok for _, ok in server.posts)
                routes = [route for route, _ in server.posts]
                assert routes.count("/api/curves") >= 3 and "/api/audit" in routes
                print(browser.capabilities["browserVersion"])
            finally:
                server.shutdown()
                thread.join()
