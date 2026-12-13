"""Workspace-only ONNX presets. Keep the shared retrieval config schema unchanged."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unicodedata

FILENAME = "studio_embedding_profiles.json"
_MAX_BYTES = 1024 * 1024


def profile_name(value: object) -> str:
    if not isinstance(value, str) or any(unicodedata.category(c) == "Cc" for c in value):
        raise ValueError("프로필 이름에 제어 문자를 사용할 수 없습니다.")
    name = unicodedata.normalize("NFC", value.strip())
    if not 1 <= len(name) <= 64:
        raise ValueError("프로필 이름을 1~64자로 입력하세요.")
    return name


def preferences(root: Path) -> dict:
    path = root / "state" / FILENAME
    if path.parent.is_symlink() or path.is_symlink():
        raise ValueError("모델 프로필 경로에 심볼릭 링크를 사용할 수 없습니다.")
    if not path.exists():
        return {"version": 1, "profiles": {}, "active": None, "disabled": False}
    try:
        if not path.is_file() or path.stat().st_size > _MAX_BYTES:
            raise ValueError
        data = json.loads(path.read_text(encoding="utf-8"))
        if (not isinstance(data, dict) or data.get("version") != 1
                or "active" not in data or type(data.get("disabled")) is not bool or not isinstance(data.get("profiles"), dict)
                or any(profile_name(k) != k or not isinstance(v, dict) for k, v in data["profiles"].items())
                or (data.get("active") is not None and data["active"] not in data["profiles"])):
            raise ValueError
        return data
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        raise ValueError("위키의 모델 프로필 파일을 확인하세요.") from exc


def disabled(root: Path) -> bool:
    try:
        return preferences(root)["disabled"]
    except ValueError:
        # Never enable inference because the local preference was unreadable.
        return True


def write_json(path: Path, data: dict) -> None:
    raw = (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode()
    if len(raw) > _MAX_BYTES:
        raise ValueError("저장할 모델 설정이 너무 큽니다.")
    path.parent.mkdir(exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix="." + path.stem + "-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(raw)
        os.chmod(temp, 0o600)
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)
