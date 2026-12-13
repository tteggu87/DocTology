"""Entry point for the standalone Studio backend."""
from multiprocessing import freeze_support

if __name__ == "__main__":
    freeze_support()
    from studio.__main__ import main

    raise SystemExit(main())
