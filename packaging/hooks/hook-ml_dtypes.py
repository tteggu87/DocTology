"""Keep the Windows wheel's DLLs in their original sibling directory."""
import sys

if sys.platform == "win32":
    from PyInstaller.utils.hooks import collect_delvewheel_libs_directory

    datas, binaries = collect_delvewheel_libs_directory("ml_dtypes")
