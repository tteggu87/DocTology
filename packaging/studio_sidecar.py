"""Entry point for the standalone Studio backend."""
from multiprocessing import freeze_support

if __name__ == "__main__":
    freeze_support()
    import sys
    import os
    if os.environ.get("STUDIO_SMOKE_TRACE") == "1":
        import faulthandler
        faulthandler.dump_traceback_later(20, repeat=True)
    if sys.argv[1:] == ["--check-runtime"]:
        import onnx
        import onnxruntime
        import tokenizers

        print("ONNX", onnx.__version__, "Runtime", onnxruntime.__version__, "tokenizers", tokenizers.__version__)
        raise SystemExit(0)
    from studio.__main__ import main

    raise SystemExit(main())
