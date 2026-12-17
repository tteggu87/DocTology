"""Build a self-contained Studio sidecar with an external embedding model."""
from __future__ import annotations

import argparse
from pathlib import Path
import shutil
import subprocess
import sys
import sysconfig
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parents[1]
NAME = "doctology-studio"
EXE = ".exe" if sys.platform == "win32" else ""
# These are the only Studio modules distributed as native extensions. The
# canonical Python sources stay in the repository for development and tests.
NATIVE_MODULES = (
    "studio.core.query_terms", "studio.core.technical_terms", "studio.core.precision",
    "studio.core.source_context", "studio.core.search_profiles", "studio.core.sleek_ranking",
    "studio.core.vector_search", "studio.core.evidence_check", "studio.core.retrieval",
)
SKILLS = {
    "llm-wiki-bootstrap": ("bootstrap_llm_wiki", "raw_retrieval", "reindex_sqlite_operational",
                           "vault_config_lock", "wiki_retrieval"),
    "llm-wiki-loop": ("pipeline_check", "wiki_batch", "wiki_loop", "wiki_workflow"),
}
WEB = ("app.js", "chat.js", "graph.js", "index.html", "ingest.js", "intake.js",
       "intro.css", "intro.js", "layout_resize.js", "lint_actions.js", "loom.js",
       "markdown.js", "outlook.js", "pipeline_deck.js", "reader.js", "styles.css", "tracker.js")
EXCLUDED = {".onnx", ".ort", ".safetensors", ".gguf", ".pt", ".pth", ".ckpt", ".onnx_data",
            ".sqlite", ".sqlite3", ".db", ".env", ".pem", ".key"}
PRIVATE_NAMES = {"tokenizer.json", "tokenizer_config.json", "pytorch_model.bin", "model.bin",
                 "retrieval_config.json", "studio_llm_config.json", "studio_embedding_profiles.json", ".env"}
COMMON_HIDDEN_IMPORTS = (
    "numpy", "onnx", "onnxruntime", "tokenizers", "yaml", "sqlite3", "pypdf", "PIL.Image", "html2text",
    "onnx.onnx_cpp2py_export", "ml_dtypes._ml_dtypes_ext", "google._upb._message",
)
WINDOWS_OUTLOOK_IMPORTS = (
    "pythoncom", "pywintypes", "win32api", "win32timezone",
    "win32com", "win32com.client", "win32com.client.dynamic",
    "win32com.client.gencache", "win32com.client.build", "win32com.client.CLSIDToClass",
)
COPY_METADATA_PACKAGES = ("langgraph", "langchain-core", "pypdf", "Pillow", "onnx", "onnxruntime", "tokenizers", "html2text")


def hidden_imports(*, platform: str = sys.platform) -> tuple[str, ...]:
    """Explicit PyInstaller hidden imports, including Windows Classic Outlook COM modules."""
    if platform == "win32":
        return (*COMMON_HIDDEN_IMPORTS, *WINDOWS_OUTLOOK_IMPORTS)
    return COMMON_HIDDEN_IMPORTS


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


def native_path(module: str) -> Path:
    return Path(*module.split(".")).with_suffix(sysconfig.get_config_var("EXT_SUFFIX"))


def native_options(staging: Path) -> list[str]:
    options = []
    for module in NATIVE_MODULES:
        path = native_path(module)
        binary = staging / "native" / path
        if not binary.is_file() or binary.is_symlink() or not binary.stat().st_size:
            raise ValueError(f"Missing native extension: {module}")
        # PyInstaller must not discover a second Python implementation via ROOT.
        options.extend(["--exclude-module", module, "--add-binary", f"{binary}:{path.parent.as_posix()}"])
    # Static analysis cannot follow imports inside compiled extensions.
    for dependency in ("studio.core.passage_index", "studio.core.passage_windows", "studio.core.extra_index",
                       "studio.core.model_preferences", "functools", "unicodedata"):
        options.extend(["--hidden-import", dependency])
    return options


def verify_archive(executable: Path) -> None:
    # Inspect both the executable's CArchive and its compressed Python archive.
    from PyInstaller.archive.readers import pkg_archive_contents
    check_archive_entries(pkg_archive_contents(str(executable), recursive=True))


def check_archive_entries(entries: list[str]) -> None:
    if "studio.core.llm" not in entries:
        raise ValueError("Cannot verify the Studio Python archive")
    for entry in entries:
        name = entry.replace("\\", ".").replace("/", ".")
        if name in NATIVE_MODULES or name.removesuffix(".pyc").removesuffix(".py") in NATIVE_MODULES:
            raise ValueError(f"Protected module in Python archive: {entry}")


def verify(folder: Path) -> None:
    """The release artifact never includes a workspace, key or embedding model."""
    native_files = {Path("_internal") / native_path(name) for name in NATIVE_MODULES}
    for file in folder.rglob("*"):
        relative = file.relative_to(folder)
        # PyInstaller creates internal shared library links on macOS/Linux.
        if file.is_symlink() and (sys.platform == "win32"
                                  or not file.resolve(strict=True).is_relative_to(folder.resolve())):
            raise ValueError(f"Unexpected release link: {relative}")
        if file.is_file() and relative.as_posix() != "_internal/certifi/cacert.pem" and (
            (relative.is_relative_to("_internal/studio/core") and relative not in native_files
             and relative.name != "kordoc_bridge.mjs")
            or file.suffix.lower() in EXCLUDED or file.name.lower() in PRIVATE_NAMES
            or file.name.lower().endswith(".onnx.data") or file.name.lower().startswith(".env.")
            or set(p.lower() for p in relative.parts[:-1]) & {"state", "raw", "wiki", ".git", ".venv"}
        ):
            raise ValueError(f"Unexpected release file: {relative}")
    runtime = folder / "_internal"
    required = [folder / (NAME + EXE), runtime / "node" / ("node" + EXE), runtime / "node/LICENSE",
                runtime / "studio/node_modules/kordoc/dist/index.js",
                *(folder / path for path in native_files),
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
        subprocess.run([sys.executable, str(ROOT / "packaging/compile_core.py")], cwd=staging, check=True)
        stage_parser(staging, node)
        command = [sys.executable, "-m", "PyInstaller", "--name", NAME, "--onedir", "--console", "--noupx",
                   "--distpath", str(staging / "dist"), "--workpath", str(staging / "work"),
                   "--specpath", str(staging), "--paths", str(ROOT),
                   "--additional-hooks-dir", str(ROOT / "packaging/hooks"), "--collect-submodules", "langgraph"]
        command.extend(native_options(staging))
        for package in hidden_imports():
            command.extend(["--hidden-import", package])
        for package in COPY_METADATA_PACKAGES:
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
        verify_archive(bundle / (NAME + EXE))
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
