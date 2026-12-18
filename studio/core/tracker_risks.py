"""Read-only evidence checks and historical risk signals for the weekly tracker."""
from collections import Counter, OrderedDict
from datetime import date, datetime, timezone
import math
from pathlib import Path, PurePosixPath
import re
from threading import Lock
import unicodedata
from weakref import WeakKeyDictionary

from .chat_tools import _frontmatter_fields, _parse_facts, _timestamp
from .retrieval import DocumentInventory, UnifiedRetrieval


_DATE_OR_WEEK = re.compile(
    r"\b\d{4}[-./]\d{1,2}[-./]\d{1,2}\b"
    r"|\b\d{4}\s*년\s*\d{1,2}\s*월\s*\d{1,2}\s*일"
    r"|\b\d{1,2}\s*월\s*\d{1,2}\s*일"
    r"|(?<!\d)(?:0?[1-9]|1[0-2])[./](?:0?[1-9]|[12]\d|3[01])(?=\s*(?:기준|예정|까지|보고|현재|\())"
    r"|\b(?:20\d{2}-)?w\d{1,2}\b"
    r"|\b\d{1,2}\s*주\s*차",
    re.IGNORECASE,
)
_PROGRESS_NUMBERS = re.compile(r"[+-]?\d+(?:[.,]\d+)*(?:\s*/\s*\d+(?:[.,]\d+)*)?\s*%?")
_WORDS = re.compile(r"[^\W_]+")
_ALIBI_LIMIT = 16
_ALIBI_CANDIDATE_POOL = 48
_ALIBI_SEMANTIC_FLOOR = 0.45
_ALIBI_MAX_SCAN_FILES = 400
_MAX_OBSERVATION_GAP_DAYS = 14
_cache_lock = Lock()
_alibi_caches = WeakKeyDictionary()


def invalidate_tracker_alibis(store):
    with _cache_lock:
        if (cache := _alibi_caches.pop(store, None)) is not None:
            cache.invalidate()


def _normalized(text):
    return unicodedata.normalize("NFKC", text).casefold()


def _copy_text(row):
    return " ".join(part for part in (row["summary"], row["next_action"]) if part)


def _copy_similarity(left, right):
    left, right = (_DATE_OR_WEEK.sub(" ", _normalized(text)) for text in (left, right))
    if [part.strip() for part in _PROGRESS_NUMBERS.findall(left)] != [
        part.strip() for part in _PROGRESS_NUMBERS.findall(right)
    ]:
        return 0.0
    left, right = (" ".join(_WORDS.findall(value)) for value in (left, right))
    if not left or not right:
        return 0.0
    if left == right:
        return 1.0
    a, b = (Counter(value[i:i + 3] for i in range(len(value) - 2)) for value in (left, right))
    if not a or not b:
        return 0.0
    return sum(count * b[gram] for gram, count in a.items()) / math.sqrt(
        sum(count ** 2 for count in a.values()) * sum(count ** 2 for count in b.values())
    )


def observation_risks(observations, repeat_weeks):
    repeat_weeks = max(2, repeat_weeks)
    weekly = {row["report_week"]: row for row in observations}
    consecutive = []
    for week, row in reversed(weekly.items()):
        monday = date.fromisoformat(f"{week}-1")
        if row["analysis_status"] == "done" or (
            consecutive and (consecutive[-1][0] - monday).days > _MAX_OBSERVATION_GAP_DAYS
        ):
            break
        consecutive.append((monday, row))
        if len(consecutive) == repeat_weeks:
            break
    copy_diff = None
    if len(consecutive) == repeat_weeks:
        pairs = [(prior, current, _copy_similarity(_copy_text(prior), _copy_text(current)))
                 for (_, current), (_, prior) in zip(consecutive, consecutive[1:])]
        if all(score >= 0.85 and prior["due_date"] == current["due_date"]
               for prior, current, score in pairs):
            prior, current, score = pairs[0]
            copy_diff = {"prevWeek": prior["report_week"], "currWeek": current["report_week"],
                         "prevText": _copy_text(prior), "currText": _copy_text(current),
                         "similarity": round(score, 3)}
    due_history = []
    handoffs = []
    for row in weekly.values():
        due = row["due_date"]
        if due and (not due_history or due_history[-1] != due):
            due_history.append(due)
    for row in observations:
        department = row.get("department")
        if department and (not handoffs or handoffs[-1] != department):
            handoffs.append(department)
    slips = [(date.fromisoformat(curr) - date.fromisoformat(prev)).days
             for prev, curr in zip(due_history, due_history[1:]) if curr > prev]
    return {"copyPasteDiff": copy_diff, "dueSlipCount": len(slips), "dueSlipDays": sum(slips),
            "dueHistory": due_history, "handoffHistory": handoffs}


def _in_weekly_folder(path, folders):
    return any(path == folder or path.startswith(f"{folder}/") for folder in folders)


def _received_instant(value):
    if not isinstance(value, str) or len(value) <= 10:
        return None
    _, timestamp = _timestamp(value)
    if not timestamp:
        return None
    instant = datetime.fromisoformat(timestamp)
    return instant if instant.tzinfo else instant.replace(tzinfo=timezone.utc)


def _document_date(path, excerpt, file):
    excerpt = excerpt.removeprefix("\ufeff").replace("\r\n", "\n")
    fields = {}
    if excerpt.startswith("---\n"):
        header, delimiter, _ = excerpt[4:].partition("\n---\n")
        if delimiter:
            fields = _frontmatter_fields(header)
    received_at = _received_instant(fields.get("received_at"))
    for key in ("report_date", "reportDate", "email_date", "file_date"):
        value = fields.get(key)
        if isinstance(value, str) and (day := _timestamp(value)[0]):
            return day, received_at
    if day := _parse_facts(path, excerpt, "").meta.date:
        return day, received_at
    name = PurePosixPath(path).name
    if day := _timestamp(name[:10])[0]:
        return day, received_at
    day = datetime.fromtimestamp(file.stat(follow_symlinks=False).st_mtime).date().isoformat()
    return day, received_at


class _AlibiCache:
    def __init__(self):
        self.lock = Lock()
        self.revisions = OrderedDict()
        self.invalidated = False

    def invalidate(self):
        with self.lock:
            # This instance is a retired generation. Older requests still hold it.
            self.invalidated = True
            self.revisions.clear()

    def search(self, root, revision, item_id, cutoff, lookup):
        key = (root, revision)
        with self.lock:
            if (hits := self.revisions.get(key)) is not None:
                self.revisions.move_to_end(key)
                if (cached := hits.get(item_id)) is not None and cached[0] == cutoff:
                    return cached[1]

        result = lookup()

        with self.lock:
            if not self.invalidated:
                hits = self.revisions.setdefault(key, {})
                self.revisions.move_to_end(key)
                if len(self.revisions) > 4:
                    self.revisions.popitem(last=False)
                hits[item_id] = (cutoff, result)
        return result


class TrackerAlibiSearch:
    """Share the filtered inventory across bounded searches within one state request."""

    def __init__(self, root, store, revision, folders, retrieval=None):
        self.root = Path(root)
        self.revision = revision
        self.folders = tuple(folder.rstrip("/") for folder in folders)
        self.retrieval = retrieval if retrieval is not None else UnifiedRetrieval(self.root, mode="wiki")
        self.inventory = None
        self._inv_lock = Lock()
        with _cache_lock:
            self.cache = _alibi_caches.get(store)
            if self.cache is None:
                self.cache = _alibi_caches[store] = _AlibiCache()

    def _ensure_inventory(self):
        if self.inventory is not None:
            return self.inventory
        with self._inv_lock:
            if self.inventory is None:
                paths = {
                    path: candidate for path, candidate in self.retrieval.inventory().items()
                    if path.startswith(("raw/", "wiki/")) and not _in_weekly_folder(path, self.folders)
                }
                self.inventory = DocumentInventory(self.retrieval, paths)
            return self.inventory

    def lookup(self, item_id, title, owner, last_seen, last_received_at=""):
        return self.cache.search(str(self.root), self.revision, item_id, (last_seen, last_received_at),
                                 lambda: self._search(title, owner, last_seen, _received_instant(last_received_at)))

    def _search(self, title, owner, last_seen, last_received_at):
        inventory = self._ensure_inventory()
        query = " ".join((title, owner)).strip()
        result = self.retrieval.search(query, lexical_only=False, limit=_ALIBI_CANDIDATE_POOL,
                                       max_scan_files=_ALIBI_MAX_SCAN_FILES, inventory=inventory)
        # Retrieval can match query terms independently. Require title overlap
        # on lexical-only hits, while requiring a score floor on semantic/hybrid hits.
        terms = {word for word in _WORDS.findall(_normalized(title)) if len(word) >= 2}
        full_title = " ".join(_WORDS.findall(_normalized(title)))
        hits = []
        for candidate in result.candidates[:_ALIBI_CANDIDATE_POOL]:
            path = candidate.path
            if path not in inventory:
                continue
            try:
                header = self.retrieval.read_document(path, limit=8192, resolve_links=False)
                day, received_at = _document_date(path, header.excerpt, inventory[path])
            except (OSError, ValueError, RuntimeError):
                continue
            later = received_at > last_received_at if received_at and last_received_at else day > last_seen
            if not later or not full_title:
                continue
            text = " ".join(_WORDS.findall(_normalized(
                f"{candidate.title} {candidate.snippet} {header.excerpt}"
            )))
            lexical_match = full_title in text or (
                bool(terms) and sum(term in text for term in terms) * 2 > len(terms)
            )
            semantic_match = (
                candidate.semantic_score is not None and candidate.semantic_score >= _ALIBI_SEMANTIC_FLOOR
            )
            if not (lexical_match or semantic_match):
                continue
            hits.append({"path": path, "title": candidate.title,
                         "date": day, "snippet": candidate.snippet})
        hits.sort(key=lambda row: (row["date"], row["path"]), reverse=True)
        hits = hits[:_ALIBI_LIMIT]
        return {"status": "activity_detected" if hits else "silent", "count": len(hits), "hits": hits}
