"""Entry point for the standalone Studio backend."""
from multiprocessing import freeze_support

if __name__ == "__main__":
    freeze_support()
    import sys
    if sys.argv[1:] == ["--check-runtime"]:
        import onnx
        import onnxruntime
        import tokenizers

        print("ONNX", onnx.__version__, "Runtime", onnxruntime.__version__, "tokenizers", tokenizers.__version__)
        raise SystemExit(0)
    from studio.__main__ import main

    raise SystemExit(main())
