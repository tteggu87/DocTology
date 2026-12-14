"""Local and CI packaging orchestration without a Windows toolchain."""
from contextlib import redirect_stdout
import importlib.util
from io import StringIO
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("windows_build", ROOT / "packaging/build_windows.py")
windows = importlib.util.module_from_spec(spec)
spec.loader.exec_module(windows)


class WindowsBuildTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())) / "한글 저장소 ! &"
        self.desktop = self.root / "desktop"
        self.desktop.mkdir(parents=True)
        self.backend = self.desktop / "backend"
        bundle = self.desktop / "target/release/bundle"
        self.exe = bundle / "nsis/DocTology Studio_0.1.0_x64-setup.exe"
        self.msi = bundle / "msi/DocTology Studio_0.1.0_x64_en-US.msi"
        self.calls = []
        self.output = self.enterContext(redirect_stdout(StringIO()))
        self.enterContext(patch.object(windows.shutil, "which", side_effect=lambda name: name))
        self.enterContext(patch.object(windows.subprocess, "check_output",
                                       return_value="host: x86_64-pc-windows-msvc\n"))
        self.enterContext(patch.object(windows.subprocess, "run", side_effect=self.run_tool))
        self.fail_cargo = False
        self.write_installer = True

    def run_tool(self, args, *, cwd, env, check):
        self.calls.append(args)
        self.assertTrue(check)
        self.assertEqual(env["CARGO_TARGET_DIR"], str(self.desktop / "target"))
        if args[1] == "packaging/build_backend.py":
            staged = args[-1]
            staged.mkdir()
            (staged / "doctology-studio.exe").write_bytes(b"generated")
        elif args[1] == "packaging/smoke_backend.py":
            self.assertTrue((args[-1] / "doctology-studio.exe").is_file())
        elif args[0] in ("cargo", "npx"):
            self.assertEqual(cwd, self.desktop)
            self.assertEqual((self.backend / "doctology-studio.exe").read_bytes(), b"generated")
            if args[0] == "cargo" and self.fail_cargo:
                raise subprocess.CalledProcessError(1, args)
            if args[0] == "npx" and self.write_installer:
                for installer in [self.exe, self.msi] if "msi" in args[-1] else [self.exe]:
                    installer.parent.mkdir(parents=True, exist_ok=True)
                    installer.write_bytes(b"installer " + b"x" * len(self.calls))

    def test_bat_launcher_uses_quoted_checkout_and_noninteractive_ci(self):
        text = (ROOT / "Build-Studio-Windows.bat").read_text(encoding="ascii")
        # Tauri/tauri-winres use RC to locate the Windows resource compiler.
        self.assertNotRegex(text, r'(?im)^\s*set\s+"?RC=')
        for part in ('pushd "%~dp0"', "DisableDelayedExpansion", "py -3.12", "packaging\\build_windows.py %*",
                     "if not defined CI pause", "exit /b %STUDIO_BUILD_EXIT%"):
            self.assertIn(part, text)

    def test_repeat_local_build_and_both_ci_installers(self):
        for ci in (False, False, True):
            windows.build(self.root, ci=ci)
            self.assertEqual(self.calls[-1][-1], "nsis,msi" if ci else "nsis")
            self.assertIn("@tauri-apps/cli@2.13.1", self.calls[-1])
            self.assertIn("--include-ignored", self.calls[-2])
            self.assertIn(str(self.exe), self.output.getvalue())
            self.assertEqual(self.msi.exists(), ci)
            self.assertFalse(self.backend.exists())
        self.assertIn(str(self.msi), self.output.getvalue())

    def test_failed_host_checks_release_staging_and_do_not_package(self):
        self.backend.mkdir()
        self.fail_cargo = True
        with self.assertRaises(subprocess.CalledProcessError):
            windows.build(self.root, ci=False)
        self.assertEqual(self.calls[-1][0], "cargo")
        self.assertEqual(list(self.backend.iterdir()), [])
        self.assertFalse(self.exe.exists())

    def test_unowned_payload_and_stale_output_are_not_reused(self):
        self.backend.mkdir()
        existing = self.backend / "notes.txt"
        existing.write_text("user")
        with self.assertRaisesRegex(ValueError, "existing backend"):
            windows.build(self.root, ci=False)
        self.assertEqual(existing.read_text(), "user")
        self.assertEqual(self.calls, [])
        existing.unlink()
        self.exe.parent.mkdir(parents=True)
        self.exe.write_bytes(b"old")
        self.write_installer = False
        with self.assertRaisesRegex(ValueError, "fresh NSIS"):
            windows.build(self.root, ci=False)
        self.assertEqual(self.exe.read_bytes(), b"old")
        self.assertNotIn("Installer ready", self.output.getvalue())
