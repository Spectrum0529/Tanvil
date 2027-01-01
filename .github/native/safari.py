"""Browser-only preview of an explicit local root referrer. No wheel or file edits."""
import os
import sys
import threading

from selenium import webdriver
from selenium.common.exceptions import TimeoutException
from selenium.webdriver.common.by import By
from selenium.webdriver.safari.service import Service
from selenium.webdriver.support.ui import WebDriverWait
from tanvil.ui_server import _Handler, create_server


class Preview(_Handler):
    def _respond(self, status, content, mime="application/json"):
        if status == 200 and self.route == "/assets/app.js":
            anchor = b'      options.method = "POST";'
            assert content.count(anchor) == 1
            content = content.replace(anchor, anchor + b'\n      options.referrerPolicy = "same-origin";'
                                      b'\n      options.referrer = location.origin + "/";')
        super()._respond(status, content, mime)

    def send_response(self, code, message=None):
        if self.command == "POST":
            origin = "http://127.0.0.1:" + str(self.server.server_port)
            self.server.local_posts.append(code == 200 and self.headers.get("Origin") == origin
                                           and self.headers.get("Referer") == origin + "/")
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
        wait.until(lambda b: b.find_element(By.TAG_NAME, "html").get_attribute("lang") == code)

    ready("!document.querySelector('#desk').hidden && document.querySelector('#cohort option')")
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
        assert len(browser.find_elements(By.CSS_SELECTOR, "#ranking input:checked")) == 2
        assert browser.execute_script("return document.querySelector('#cursor').value") == "511"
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
    assert element("html").get_attribute("lang") == "en"
    assert element("#reportCount").text == "1"


if __name__ == "__main__":
    assert sys.platform == "darwin" and os.environ["HOST_KIND"] == "github-hosted"
    with webdriver.Safari(service=Service(executable_path="/usr/bin/safaridriver")) as browser:
        with create_server("tanvil-study") as server:
            server.RequestHandlerClass = Preview
            server.local_posts = []
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                check(browser, f"http://127.0.0.1:{server.server_port}/?token={server.token}")
                assert len(server.local_posts) >= 3 and all(server.local_posts)
            finally:
                server.shutdown()
                thread.join()
