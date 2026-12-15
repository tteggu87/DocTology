"""Opt-in, offline OCR for raster images and textless PDF pages."""
from __future__ import annotations

from functools import lru_cache
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import time

_MAX_PAGES = 12
_MAX_SECONDS = 45
_MAX_TSV_BYTES = 2_000_000
_MAX_PIXELS = 24_000_000
_MIN_CONFIDENCE = 75
_WORKERS = threading.BoundedSemaphore(2)
_LOCAL_PACKS = Path(__file__).resolve().parents[1] / ".tessdata"


def ocr_enabled() -> bool:
    return os.environ.get("STUDIO_OCR") == "1"


def _languages() -> str:
    return os.environ.get("STUDIO_OCR_LANG", "kor+eng").strip()


def _pack_directory() -> str:
    if configured := os.environ.get("TESSDATA_PREFIX"):
        return configured
    if all((_LOCAL_PACKS / f"{lang}.traineddata").is_file() for lang in _languages().split("+")):
        return str(_LOCAL_PACKS)
    return ""


def _stamp(path: str | Path | None) -> tuple[int, int]:
    try:
        stat = Path(path).stat() if path else None
    except OSError:
        stat = None
    return (stat.st_size, stat.st_mtime_ns) if stat else (0, 0)


def _run(command: list[str], output, deadline: float, *, source=None) -> None:
    env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TESSDATA_PREFIX")
           if key in os.environ}
    if directory := _pack_directory():
        env["TESSDATA_PREFIX"] = directory
    if not _WORKERS.acquire(timeout=max(0, deadline - time.monotonic())):
        raise subprocess.TimeoutExpired(command[0], 0)
    try:
        timeout = min(12.0, deadline - time.monotonic())
        if timeout <= 0:
            raise subprocess.TimeoutExpired(command[0], 0)
        subprocess.run(
            command, stdin=source if source is not None else subprocess.DEVNULL,
            stdout=output, stderr=subprocess.DEVNULL, check=True, timeout=timeout,
            env={**env, "OMP_THREAD_LIMIT": "1"},
        )
    finally:
        _WORKERS.release()
    output.seek(0)


@lru_cache(maxsize=8)
def _data_dir(executable: str, stamp: tuple[int, int], prefix: str) -> Path | None:
    # Ask once per executable and tessdata location. Check the actual language
    # files on each call, as a missing pack can be installed while Studio runs.
    with tempfile.TemporaryFile() as out:
        _run([executable, "--list-langs"], out, time.monotonic() + 3)
        header = out.readline(4096).decode("utf-8", errors="replace")
    match = re.search(r'in "([^"]+)"', header)
    if match:
        return Path(match[1])
    return Path(prefix) if prefix else None


def _settings() -> tuple[str, str, list[tuple[int, int]]]:
    languages = _languages()
    if not re.fullmatch(r"[A-Za-z0-9_]{1,32}(?:\+[A-Za-z0-9_]{1,32}){0,3}", languages):
        raise ValueError("Invalid OCR language selection")
    exe = shutil.which("tesseract")
    if not exe:
        raise FileNotFoundError("Tesseract is unavailable")
    directory = _data_dir(exe, _stamp(exe), _pack_directory())
    if directory is None:
        raise FileNotFoundError("Tesseract language directory is unavailable")
    packs = [_stamp(directory / f"{lang}.traineddata") for lang in languages.split("+")]
    if any(size == 0 for size, _ in packs):
        # Tesseract can silently continue using just English when Korean is missing.
        raise FileNotFoundError("A requested Tesseract language pack is unavailable")
    return exe, languages, packs


def ocr_identity(*, enabled: bool = False) -> str:
    if not enabled and not ocr_enabled():
        return "off"
    try:
        exe, languages, packs = _settings()
    except (ValueError, OSError, subprocess.SubprocessError):
        return "unavailable"
    identity = (languages, packs, _stamp(exe), _stamp(shutil.which("pdftoppm")))
    return "local-v1-" + hashlib.sha256(repr(identity).encode()).hexdigest()[:24]


def _recognize(image, deadline: float) -> tuple[str, list[str]]:
    exe, languages, _ = _settings()
    with tempfile.TemporaryFile() as out:
        _run([exe, "stdin", "stdout", "-l", languages, "--psm", "6", "-c", "tessedit_create_tsv=1"],
             out, deadline, source=image)
        raw = out.read(_MAX_TSV_BYTES + 1)
    if len(raw) > _MAX_TSV_BYTES:
        return "", ["OCR_LIMIT"]
    lines: dict[tuple[str, ...], list[str]] = {}
    confidence = []
    for row in raw.decode("utf-8").splitlines()[1:]:
        fields = row.split("\t", 11)
        if len(fields) != 12 or fields[0] != "5" or not fields[-1].strip():
            continue
        score = float(fields[10])
        if not 0 <= score <= 100:
            return "", ["OCR_FAILED"]
        confidence.append(score)
        lines.setdefault(tuple(fields[1:5]), []).append(fields[-1].strip())
    if not confidence:
        return "", ["OCR_FAILED"]
    text = "\n".join(" ".join(words) for words in lines.values())
    warnings = ["OCR_LOW_CONF"] if sum(confidence) / len(confidence) < _MIN_CONFIDENCE else []
    return text, warnings


def ocr_image(path: Path, *, enabled: bool = False) -> tuple[str, list[str]]:
    if not enabled and not ocr_enabled():
        return "", ["NEEDS_OCR"]
    deadline = time.monotonic() + _MAX_SECONDS
    try:
        from PIL import Image
        if path.stat().st_size > 25_000_000:
            return "", ["OCR_LIMIT"]
        with Image.open(path, formats=("PNG", "JPEG", "WEBP")) as image:
            if image.width * image.height > _MAX_PIXELS or getattr(image, "n_frames", 1) != 1:
                return "", ["OCR_LIMIT"]
        with path.open("rb") as source:
            return _recognize(source, deadline)
    except (ImportError, OSError, ValueError, subprocess.SubprocessError):
        return "", ["OCR_FAILED"]
    except Image.DecompressionBombError:
        return "", ["OCR_LIMIT"]


def ocr_pdf_pages(path: Path, pages: list[str], *, enabled: bool = False) -> tuple[list[str], list[str]]:
    """Fill only missing layers while preserving the original physical page numbers."""
    result = list(pages)
    if not result:
        return result, ["OCR_FAILED" if enabled or ocr_enabled() else "NEEDS_OCR"]
    missing = [i for i, page in enumerate(result) if not page.strip()]
    if not missing:
        return result, []
    if not enabled and not ocr_enabled():
        return result, ["NEEDS_OCR"]
    renderer = shutil.which("pdftoppm")
    if not renderer:
        return result, ["OCR_FAILED"]
    deadline = time.monotonic() + _MAX_SECONDS
    warnings = ["OCR_LIMIT"] if len(missing) > _MAX_PAGES else []
    for index in missing[:_MAX_PAGES]:
        try:
            number = str(index + 1)
            with tempfile.TemporaryFile() as png:
                _run([renderer, "-f", number, "-l", number, "-singlefile", "-scale-to", "2400",
                      "-png", str(path.resolve())], png, deadline)
                result[index], issues = _recognize(png, deadline)
            warnings.extend(issues)
        except (OSError, ValueError, subprocess.SubprocessError):
            warnings.append("OCR_FAILED")
            break
    return result, list(dict.fromkeys(warnings))
