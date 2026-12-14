"""Compile only the release search core, from disposable relative source paths."""
from pathlib import Path
import shutil
import sys

from Cython.Build import cythonize
from setuptools import Distribution, Extension

from build_backend import NATIVE_MODULES, ROOT


def compile_core() -> None:
    # Called in the sidecar's private staging directory. Keep generated C,
    # import libraries and all temporary build products out of the checkout.
    sources = Path("src")
    sources.mkdir()
    extensions = []
    for name in NATIVE_MODULES:
        source = Path(*name.split(".")).with_suffix(".py")
        original = ROOT / source
        if original.resolve(strict=True) != original:
            raise ValueError(f"Non-canonical core module: {source}")
        staged = sources / source
        staged.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(original, staged)
        extensions.append(Extension(name, [str(staged)], extra_compile_args=["/utf-8"] if sys.platform == "win32" else []))

    # Studio uses annotations as documentation, not as Python runtime type checks.
    modules = cythonize(extensions, compiler_directives={
        "language_level": 3, "annotation_typing": False, "infer_types": False,
        "emit_code_comments": False, "embedsignature": False,
    })
    dist = Distribution({"name": "studio-native", "ext_modules": modules})
    command = dist.get_command_obj("build_ext")
    command.build_lib = "native"
    command.build_temp = "objects"
    command.parallel = 2
    dist.run_command("build_ext")


if __name__ == "__main__":
    compile_core()
