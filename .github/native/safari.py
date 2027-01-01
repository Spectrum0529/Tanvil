"""Check both local tutorial workspaces in Safari automation windows on hosted Macs."""
import os
import sys
import threading

from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.safari.service import Service
from selenium.webdriver.support.ui import WebDriverWait
from tanvil.ui_server import create_server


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
        return wait.until(lambda b: b.execute_script("return " + expression))

    def language(code):
        click("#langEn" if code == "en" else "#langZh")
        wait.until(lambda b: b.find_element(By.TAG_NAME, "html").get_attribute("lang") == code)

    ready("!document.querySelector('#desk').hidden && document.querySelector('#cohort option')")
    assert "?" not in browser.current_url
    language("en")
    browser.execute_script("""
        const picker = document.querySelector('#cohort');
        picker.selectedIndex = [...picker.options].findIndex(o => o.text.startsWith('full'));
        picker.dispatchEvent(new Event('change'));
    """)
    ready("document.querySelectorAll('#ranking input').length === 10")
    if element("#clear").is_enabled():
        click("#clear")
    for i in (1, 2):
        click(f"#ranking tr:nth-child({i}) input")
    ready("!document.querySelector('#worst').disabled && document.querySelector('#plot svg')")
    click("#worst")
    day = element("#cursor").get_property("value")
    for code in ("zh-CN", "en"):
        language(code)
        assert len(browser.find_elements(By.CSS_SELECTOR, "#ranking input:checked")) == 2
        assert element("#cursor").get_property("value") == day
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
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                check(browser, f"http://127.0.0.1:{server.server_port}/?token={server.token}")
            finally:
                server.shutdown()
                thread.join()
