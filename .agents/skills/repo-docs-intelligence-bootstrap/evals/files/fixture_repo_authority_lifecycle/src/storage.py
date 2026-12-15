from pathlib import Path


def record_path(storage_root: Path, record_id: int) -> Path:
    return storage_root / "records" / f"{record_id}.json"
