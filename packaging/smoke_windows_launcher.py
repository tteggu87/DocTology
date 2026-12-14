"""Exercise the source BAT in Windows Edge. See studio-windows-startup.yml for setup."""
from contextlib import contextmanager
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import time

from playwright.sync_api import expect, sync_playwright


ROOT = Path(__file__).resolve().parents[1]


@contextmanager
def launch(workspace: Path):
    # Intercept only Python's browser handoff. Test the exact URL opened by the
    # BAT without leaving a default browser window running on the test machine.
    (workspace / "sitecustomize.py").write_text(
        "from pathlib import Path\nimport webbrowser\n"
        "def capture(url):\n"
        "    Path(__file__).with_name('opened.txt').write_text(url, encoding='ascii')\n"
        "    return True\n"
        "webbrowser.open = capture\n", encoding="ascii",
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith(("WIKI_ONNX_", "OPENAI_"))}
    env.update(PYTHONPATH=str(workspace), PYTHONIOENCODING="utf-8", CI="1",
               OPENAI_BASE_URL="http://127.0.0.1:9/v1", STUDIO_KORDOC_DIR="off", STUDIO_OCR="0")
    env.pop("WIKI_TOKENIZER", None)
    command = ["cmd.exe", "/d", "/c", "Studio-v2.bat", "--root", str(workspace)]
    with subprocess.Popen(command, cwd=ROOT, env=env) as child:
        try:
            handoff = workspace / "opened.txt"
            deadline = time.monotonic() + 40
            while time.monotonic() < deadline and child.poll() is None:
                url = handoff.read_text(encoding="ascii") if handoff.exists() else ""
                if re.fullmatch(r"http://127\.0\.0\.1:\d+", url):
                    yield url
                    return
                time.sleep(0.1)
            raise RuntimeError(f"BAT did not open Studio (exit {child.poll()})")
        finally:
            if child.poll() is None:
                subprocess.run(["taskkill", "/PID", str(child.pid), "/T", "/F"], check=True, timeout=15)


def check_browser(browser, url: str, workspace: Path, *, missing_actions: bool):
    page = browser.new_page(viewport={"width": 1440, "height": 900})
    page.set_default_timeout(15000)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    blocked = []

    def hide_optional_module(route):
        blocked.append(route.request.url)
        route.fulfill(status=404, content_type="application/json", body='{"error":"Not found"}')

    if missing_actions:
        page.route("**/lint_actions.js*", hide_optional_module)
    try:
        page.goto(url)
        expect(page.locator("#studio-intro")).to_be_hidden(timeout=12000)
        expect(page.locator("#health-pill")).to_have_text("연결됨", timeout=15000)
        expect(page.locator("#workspace-root")).to_have_text(workspace.name)
        page.locator("#llm-settings-btn").click()
        expect(page.locator("#llm-settings-dialog")).to_be_visible()
        page.locator("#llm-settings-cancel").click()
        page.locator("#model-select").select_option("")
        page.locator("#model-input").fill("company-model")
        page.locator("#reasoning-effort-select").select_option("effort:max")
        page.locator("#tab-ingest").click()
        expect(page.locator("#view-ingest")).to_be_visible()
        expect(page.locator("#reasoning-effort-select")).to_have_value("effort:max")
        page.locator("#inspector-tab-lint").click()
        page.locator("#run-lint-btn").click()
        expect(page.locator("#lint-summary-badge")).to_have_text("점검 완료", timeout=15000)
        if missing_actions:
            assert blocked, "The stale-server scenario did not intercept the optional module"
        else:
            expect(page.locator("#lint-select-btn")).to_be_visible()
        page.locator("#tab-chat").click()
        expect(page.locator("#view-chat")).to_be_visible()
        assert not errors, errors
        print(f"Studio controls work after startup (missing lint actions: {missing_actions})")
    finally:
        page.close()


def check_retry(browser, url: str):
    # Leave just the first session request unanswered. A hanging local server
    # must lead to a usable retry link rather than a permanently disabled page.
    page = browser.new_page(reduced_motion="reduce")
    try:
        stalled = []
        page.route("**/api/v2/session", lambda route: stalled.append(route), times=1)
        page.goto(url)
        expect(page.locator("#startup-notice")).to_be_visible(timeout=16000)
        expect(page.locator("#startup-message")).to_contain_text("시간 초과")
        assert len(stalled) == 1
        page.locator("#startup-notice a").click()
        expect(page.locator("#health-pill")).to_have_text("연결됨", timeout=15000)
        expect(page.locator("#startup-notice")).to_be_hidden()
        print("Session timeout and in-page retry passed")
    finally:
        page.close()


if __name__ == "__main__":
    with TemporaryDirectory(prefix="studio launcher ") as temp, sync_playwright() as pw:
        root = Path(temp).resolve() / "한글 작업 폴더"
        (root / "wiki").mkdir(parents=True)
        (root / "raw").mkdir()
        (root / "raw/note.md").write_text("# Sample\nLocal only.\n", encoding="utf-8")
        with launch(root) as base, pw.chromium.launch(channel="msedge", headless=True) as edge:
            for missing in (False, True):
                check_browser(edge, base, root, missing_actions=missing)
            check_retry(edge, base)
