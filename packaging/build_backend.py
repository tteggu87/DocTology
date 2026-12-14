"""Build a self-contained Studio sidecar with an external embedding model."""
from __future__ import annotations

import argparse
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parents[1]
NAME = "doctology-studio"
EXE = ".exe" if sys.platform == "win32" else ""
SKILLS = {
    "llm-wiki-bootstrap": ("bootstrap_llm_wiki", "raw_retrieval", "reindex_sqlite_operational",
                           "vault_config_lock", "wiki_retrieval"),
    "llm-wiki-loop": ("pipeline_check", "wiki_batch", "wiki_loop", "wiki_workflow"),
}
WEB = ("app.js", "graph.js", "index.html", "intro.css", "intro.js", "loom.js",
       "lint_actions.js", "markdown.js", "pipeline_deck.js", "styles.css")
EXCLUDED = {".onnx", ".ort", ".safetensors", ".gguf", ".pt", ".pth", ".ckpt", ".onnx_data",
            ".sqlite", ".sqlite3", ".db", ".env", ".pem", ".key"}
PRIVATE_NAMES = {"tokenizer.json", "tokenizer_config.json", "pytorch_model.bin", "model.bin",
                 "retrieval_config.json", "studio_llm_config.json", "studio_embedding_profiles.json", ".env"}


def resources():
    """Only the static UI and product helpers loaded by file path."""
    yield Path("studio/core/kordoc_bridge.mjs")
    for name in WEB:
        yield Path("studio/web") / name
    for name, scripts in SKILLS.items():
        skill = Path(".agents/skills") / name
        yield skill / "SKILL.md"
        for script in scripts:
            yield skill / "scripts" / (script + ".py")


def verify(folder: Path) -> None:
    """The release artifact never includes a workspace, key or embedding model."""
    for file in folder.rglob("*"):
        relative = file.relative_to(folder)
        # PyInstaller creates internal shared library links on macOS/Linux.
        if file.is_symlink() and (sys.platform == "win32"
                                  or not file.resolve(strict=True).is_relative_to(folder.resolve())):
            raise ValueError(f"Unexpected release link: {relative}")
        if file.is_file() and relative.as_posix() != "_internal/certifi/cacert.pem" and (
            file.suffix.lower() in EXCLUDED or file.name.lower() in PRIVATE_NAMES
            or file.name.lower().endswith(".onnx.data") or file.name.lower().startswith(".env.")
            or set(p.lower() for p in relative.parts[:-1]) & {"state", "raw", "wiki", ".git", ".venv"}
        ):
            raise ValueError(f"Unexpected release file: {relative}")
    runtime = folder / "_internal"
    required = [folder / (NAME + EXE), runtime / "node" / ("node" + EXE), runtime / "node/LICENSE",
                runtime / "studio/node_modules/kordoc/dist/index.js",
                *(runtime / path for path in resources())]
    for item in required:
        if not item.is_file() or not item.stat().st_size:
            raise ValueError(f"Missing release file: {item.relative_to(folder)}")


def stage_parser(root: Path, node: Path) -> None:
    """Install the locked parser without reading local node_modules or running install scripts."""
    npm = shutil.which("npm")
    if not npm:
        raise ValueError("npm required")
    node = node.resolve(strict=True)
    subprocess.run([node, "-e", "if (+process.versions.node.split('.')[0] < 20) process.exit(1)"], check=True)
    license_file = next((path for prefix in (node.parent, node.parent.parent)
                         for path in (prefix / "LICENSE", prefix / "LICENSE.txt") if path.is_file()), None)
    if not license_file:
        raise ValueError("Use a Node.js distribution containing LICENSE alongside node.exe or above bin/")
    for filename in ("package.json", "package-lock.json"):
        shutil.copy2(ROOT / "studio" / filename, root / filename)
    subprocess.run([npm, "ci", "--ignore-scripts", "--omit=optional", "--omit=dev", "--no-bin-links",
                    "--no-audit", "--no-fund"], cwd=root, check=True)
    (root / "node").mkdir()
    shutil.copy2(node, root / "node" / ("node" + EXE))
    shutil.copy2(license_file, root / "node/LICENSE")


def parser_exclusions(directory: str, names: list[str]) -> set[str]:
    """Keep parser code, omit kordoc's unused document-authoring examples.

    Those filenames cannot be represented in the default WiX database code
    page. User documents are never installation resources.
    """
    omitted = shutil.ignore_patterns("*.map", "*.d.ts", ".package-lock.json")(directory, names)
    if Path(directory).parts[-2:] == ("node_modules", "kordoc"):
        omitted.add("templates")
    return omitted


def build(output: Path, node: Path) -> None:
    if output.is_symlink() or (output.exists() and (not output.is_dir() or any(output.iterdir()))):
        raise ValueError("Choose a new or empty output directory")
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="doctology-build-", dir=output.parent) as tmp:
        staging = Path(tmp).resolve()
        stage_parser(staging, node)
        command = [sys.executable, "-m", "PyInstaller", "--name", NAME, "--onedir", "--console", "--noupx",
                   "--distpath", str(staging / "dist"), "--workpath", str(staging / "work"),
                   "--specpath", str(staging), "--paths", str(ROOT),
                   "--additional-hooks-dir", str(ROOT / "packaging/hooks"), "--collect-submodules", "langgraph"]
        for package in ("numpy", "onnx", "onnxruntime", "tokenizers", "yaml", "sqlite3", "pypdf", "PIL.Image",
                        "onnx.onnx_cpp2py_export", "ml_dtypes._ml_dtypes_ext", "google._upb._message"):
            command.extend(["--hidden-import", package])
        for package in ("langgraph", "langchain-core", "pypdf", "Pillow", "onnx", "onnxruntime", "tokenizers"):
            command.extend(["--copy-metadata", package])
        for asset in resources():
            source = ROOT / asset
            if source.resolve(strict=True) != source:
                raise ValueError(f"Non-canonical application resource: {asset}")
            command.extend(["--add-data", f"{source}:{asset.parent.as_posix()}"])
        command.append(str(ROOT / "packaging/studio_sidecar.py"))
        subprocess.run(command, cwd=staging, check=True)
        bundle = staging / "dist" / NAME
        runtime = bundle / "_internal"
        shutil.copytree(staging / "node", runtime / "node")
        shutil.copytree(staging / "node_modules", runtime / "studio/node_modules",
                        ignore=parser_exclusions)
        verify(bundle)
        if output.exists():
            output.rmdir()
        bundle.rename(output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "desktop/backend")
    parser.add_argument("--node", type=Path, default=shutil.which("node"),
                        help="Standalone node.exe or node binary from the target platform's distribution")
    options = parser.parse_args()
    if not options.node:
        parser.error("Node.js 20 or later is required")
    build(options.output.absolute(), options.node)
