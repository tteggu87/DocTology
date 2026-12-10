"""Check Studio's kinetic opening and the policy under which the browser runs it."""
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from urllib.request import urlopen

from studio.api.server import StudioServerApp, create_server
from studio.core.llm import CallableLLMClient

WEB = Path(__file__).resolve().parents[1] / "studio" / "web"


class TestStudioV2Intro(unittest.TestCase):
    def test_http_assets_and_headers(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        (root / "wiki").mkdir()
        app = StudioServerApp(workspace_root=root, mode="wiki", llm=CallableLLMClient(lambda req: "ok"))
        self.addCleanup(app.close)
        server = create_server(app, port=0)
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

        types = {"intro.js": "application/javascript", "intro.css": "text/css"}
        for filename, mime in types.items():
            with self.subTest(asset=filename):
                url = f"http://127.0.0.1:{server.server_port}/{filename}"
                with urlopen(url, timeout=5) as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.headers.get_content_type(), mime)
                    self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
                    csp = response.headers["Content-Security-Policy"]
                    directives = {d.strip() for d in csp.split(";")}
                    self.assertIn("script-src 'self'", directives)
                    self.assertIn("style-src 'self'", directives)
                    self.assertEqual(response.read(), (WEB / filename).read_bytes())

    def test_canvas_lifecycle_contract(self):
        js = (WEB / "intro.js").read_text(encoding="utf-8")
        self.assertNotRegex(js, r"innerHTML|outerHTML")
        self.assertRegex(js, r"globalThis\.DocTologyIntro\s*=\s*\{\s*replay,\s*dismiss\s*\}")
        for method in ("requestAnimationFrame", "cancelAnimationFrame"):
            self.assertRegex(js, rf"\b{method}\(")
        self.assertIn("prefers-reduced-motion: reduce", js)

    def test_animation_styles(self):
        css = (WEB / "intro.css").read_text(encoding="utf-8")
        self.assertNotRegex(css, re.compile(r"transition\s*:\s*all\b", re.I))
        self.assertIn("@media (prefers-reduced-motion: reduce)", css)
        for selector in (r"\.intro-char", r"\.studio-intro\.is-exiting"):
            with self.subTest(selector=selector):
                rule = re.search(selector + r"\s*\{[^{}]*?animation:\s*([\w-]+)", css)
                self.assertIsNotNone(rule)
                self.assertIn(f"@keyframes {rule[1]}", css)
