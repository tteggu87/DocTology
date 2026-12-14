"""Windows x64 release build, invoked by Build-Studio-Windows.bat."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import sysconfig
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parents[1]
TAURI_CLI = "@tauri-apps/cli@2.13.1"


def installers(folder: Path, pattern: str) -> dict[Path, tuple[int, int]]:
    """Snapshot existing outputs so old installers cannot pass a failed build."""
    result = {}
    for path in folder.glob(pattern):
        if path.is_file() and not path.is_symlink():
            info = path.stat()
            if info.st_size:
                result[path] = (info.st_mtime_ns, info.st_size)
    return result


def build(root: Path, *, ci: bool) -> None:
    desktop = root / "desktop"
    backend = desktop / "backend"
    if backend.is_symlink() or (hasattr(backend, "is_junction") and backend.is_junction()) or (
        backend.exists() and (not backend.is_dir() or any(backend.iterdir()))
    ):
        raise ValueError(f"Move the existing backend to a safe location before building: {backend}")

    tools = {name: shutil.which(name) for name in ("node", "npm", "npx", "cargo", "rustc")}
    missing = [name for name, path in tools.items() if not path]
    if missing:
        raise ValueError(f"Missing build tools: {', '.join(missing)}. Install Node.js 24 and Rust MSVC x64.")
    host = subprocess.check_output([tools["rustc"], "-vV"], text=True)
    if "host: x86_64-pc-windows-msvc" not in host.splitlines():
        raise ValueError("Select the x86_64-pc-windows-msvc Rust toolchain and install MSVC C++ build tools.")

    env = os.environ.copy()
    env.pop("CARGO_BUILD_TARGET", None)
    env["CARGO_TARGET_DIR"] = str(desktop / "target")
    env["STUDIO_RERANK"] = "0"

    def run(label, *command, cwd=root):
        print(f"\n[Studio] {label}", flush=True)
        subprocess.run(command, cwd=cwd, env=env, check=True)

    venv = root / "packaging/build/venv"
    python = venv / "Scripts/python.exe"
    run("Preparing isolated Python 3.12", sys.executable, "-m", "venv", venv)
    run("Installing build dependencies", python, "-m", "pip", "install", "-r", "packaging/requirements.txt")

    formats = {"nsis": "*-setup.exe"}
    if ci:
        formats["msi"] = "*.msi"
    bundle = desktop / "target/release/bundle"
    artifacts = []
    with TemporaryDirectory(dir=desktop, prefix="studio-build-") as tmp:
        staged = Path(tmp) / "backend"
        run("Building the onedir backend", python, "packaging/build_backend.py", "--output", staged)
        run("Checking the frozen backend", python, "packaging/smoke_backend.py", "--output", staged)

        # Tauri and the Rust integration test both read desktop/backend. Expose
        # only this verified payload and release the path even when Cargo fails.
        was_empty = backend.exists()
        if was_empty:
            backend.rmdir()
        staged.rename(backend)
        try:
            run("Testing the desktop host", tools["cargo"], "test", "--release", "--features",
                "custom-protocol", "--locked", "--", "--include-ignored", cwd=desktop)
            before = {name: installers(bundle / name, pattern) for name, pattern in formats.items()}
            run("Building the installer", tools["npx"], "--yes", TAURI_CLI, "build",
                "--config", "tauri.release.conf.json", "--bundles", ",".join(formats), cwd=desktop)
            for name, pattern in formats.items():
                fresh = [p for p, info in installers(bundle / name, pattern).items() if before[name].get(p) != info]
                if not fresh or (name == "nsis" and len(fresh) != 1):
                    raise ValueError(f"Expected a fresh {name.upper()} installer under {bundle / name}")
                artifacts.extend(fresh)
        finally:
            backend.rename(staged)
            if was_empty:
                backend.mkdir()

    for path in artifacts:
        print(f"\n[Studio] Installer ready: {path}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ci", action="store_true", help="Build both NSIS and MSI for the Windows workflow")
    args = parser.parse_args()
    if sys.version_info[:2] != (3, 12) or sysconfig.get_platform() != "win-amd64":
        parser.error("Use Python 3.12 on Windows x64.")
    try:
        build(ROOT, ci=args.ci)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        sys.exit(f"[Studio] {exc}")
