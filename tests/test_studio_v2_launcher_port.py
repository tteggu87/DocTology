"""The source BAT must open its own server, including after an in-place upgrade."""
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
from queue import Queue
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.request import urlopen

from studio.__main__ import main
from studio.api.server import create_server


BAT = Path(__file__).resolve().parents[1] / "Studio-v2.bat"


class StudioLauncherPortTests(unittest.TestCase):
    def test_launcher_uses_its_bound_port_and_preserves_cli_overrides(self):
        source = BAT.read_text(encoding="ascii")
        command, = [line for line in source.splitlines() if line.endswith("%*")]
        self.assertTrue(command.endswith('--root "%HERE%." --port 0 --open %*'))
        settings = {"OPENAI_API_KEY": "", "OPENAI_BASE_URL": "http://127.0.0.1:9",
                    "STUDIO_KORDOC_DIR": "off", "STUDIO_OCR": "0"}
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, settings):
            root = Path(tmp).resolve()
            args = ["--root", str(root), "--port", "0", "--open"]
            with patch("studio.__main__.create_server") as factory, patch("webbrowser.open") as browser:
                factory.return_value.server_port = 49190
                with redirect_stdout(io.StringIO()):
                    main([*args, "--port", "49190"])
                self.assertEqual(factory.call_args.kwargs["port"], 49190)
                browser.assert_called_once_with("http://127.0.0.1:49190")

            # Keep one instance listening while starting another against a separate root.
            servers = Queue()

            def bind(app, *, port):
                self.assertEqual(port, 0)
                server = create_server(app, port=port)
                servers.put(server)
                return server

            with patch("studio.__main__.create_server", bind), patch("webbrowser.open") as browser:
                with redirect_stdout(io.StringIO()):
                    threads = []
                    bound = []
                    try:
                        for number in range(2):
                            workspace = root / f"한글 작업 {number}"
                            workspace.mkdir()
                            worker = threading.Thread(target=main, args=([*args, "--root", str(workspace)],), daemon=True)
                            worker.start()
                            threads.append(worker)
                            server = servers.get(timeout=5)
                            bound.append(server)
                            url = f"http://127.0.0.1:{server.server_port}"
                            with urlopen(url + "/api/v2/health", timeout=5) as response:
                                self.assertEqual(json.load(response)["workspaceRoot"], str(workspace))
                            self.assertEqual(browser.call_args.args[0], url)
                        self.assertNotEqual(bound[0].server_port, bound[1].server_port)
                    finally:
                        for server in bound:
                            server.shutdown()
                        for worker in threads:
                            worker.join(timeout=5)
                            self.assertFalse(worker.is_alive())

    @unittest.skipUnless(os.name == "nt", "requires Windows cmd.exe")
    def test_real_bat_passes_arguments_and_preserves_failure_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "한글 폴더!"
            (root / "scripts").mkdir(parents=True)
            shutil.copy(BAT, root)
            (root / "scripts/run_studio.py").write_text(
                "import json, sys, pathlib\n"
                "pathlib.Path('args.json').write_text(json.dumps(sys.argv[1:]))\n"
                "sys.exit(17)\n", encoding="ascii")
            run = subprocess.run(["cmd.exe", "/d", "/c", BAT.name, "--port", "54321"], cwd=root,
                                 env={**os.environ, "CI": "1"}, capture_output=True, timeout=20)
            self.assertEqual(run.returncode, 17, run.stderr)
            args = json.loads((root / "args.json").read_text())
            self.assertEqual(Path(args[1]), root)
            self.assertEqual(args[2:], ["--port", "0", "--open", "--port", "54321"])
