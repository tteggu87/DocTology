"""Read-only evidence checks and historical risk signals for the weekly tracker."""
from collections import Counter, OrderedDict
from datetime import date, datetime
import math
from pathlib import Path, PurePosixPath
import re
from threading import Lock
import unicodedata
from weakref import WeakKeyDictionary

from .chat_tools import _frontmatter_fields, _parse_facts, _timestamp
from .retrieval import DocumentInventory, UnifiedRetrieval


_NUMBERS = re.compile(r"\d{4}[-./]\d{1,2}[-./]\d{1,2}|[+-]?\d+(?:[.,]\d+)*\s*%?")
_WORDS = re.compile(r"[^\W_]+")
_ALIBI_LIMIT = 16
_cache_lock = Lock()
_alibi_caches = WeakKeyDictionary()


def invalidate_tracker_alibis(store):
    with _cache_lock:
        _alibi_caches.pop(store, None)


def _normalized(text):
    return unicodedata.normalize("NFKC", text).casefold()


def _copy_text(row):
    return " ".join(part for part in (row["summary"], row["next_action"]) if part)


def _copy_similarity(left, right):
    left, right = (_normalized(text) for text in (left, right))
    if [part.strip() for part in _NUMBERS.findall(left)] != [part.strip() for part in _NUMBERS.findall(right)]:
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
        if row["analysis_status"] == "done" or (consecutive and (consecutive[-1][0] - monday).days != 7):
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
    for row in observations:
        due = row["due_date"]
        if due and (not due_history or due_history[-1] != due):
            due_history.append(due)
        department = row.get("department")
        if department and (not handoffs or handoffs[-1] != department):
            handoffs.append(department)
    slips = [(date.fromisoformat(curr) - date.fromisoformat(prev)).days
             for prev, curr in zip(due_history, due_history[1:]) if curr > prev]
    return {"copyPasteDiff": copy_diff, "dueSlipCount": len(slips), "dueSlipDays": sum(slips),
            "dueHistory": due_history, "handoffHistory": handoffs}


def _in_weekly_folder(path, folders):
    return any(path == folder or path.startswith(f"{folder}/") for folder in folders)


def _document_day(path, excerpt, file):
    excerpt = excerpt.removeprefix("\ufeff").replace("\r\n", "\n")
    fields = {}
    if excerpt.startswith("---\n"):
        header, delimiter, _ = excerpt[4:].partition("\n---\n")
        if delimiter:
            fields = _frontmatter_fields(header)
    for key in ("report_date", "reportDate", "email_date", "file_date"):
        value = fields.get(key)
        if isinstance(value, str) and (day := _timestamp(value)[0]):
            return day
    if day := _parse_facts(path, excerpt, "").meta.date:
        return day
    name = PurePosixPath(path).name
    if day := _timestamp(name[:10])[0]:
        return day
    return datetime.fromtimestamp(file.stat(follow_symlinks=False).st_mtime).date().isoformat()


class _AlibiCache:
    def __init__(self):
        self.lock = Lock()
        self.revisions = OrderedDict()

    def search(self, root, revision, item_id, last_seen, lookup):
        with self.lock:
            key = (root, revision)
            hits = self.revisions.setdefault(key, {})
            self.revisions.move_to_end(key)
            if len(self.revisions) > 4:
                self.revisions.popitem(last=False)
            cached = hits.get(item_id)
            if cached is None or cached[0] != last_seen:
                cached = hits[item_id] = (last_seen, lookup())
            return cached[1]


class TrackerAlibiSearch:
    """Share the filtered inventory across bounded searches within one state request."""

    def __init__(self, root, store, revision, folders, retrieval=None):
        self.root = Path(root)
        self.revision = revision
        self.folders = tuple(folder.rstrip("/") for folder in folders)
        self.retrieval = retrieval if retrieval is not None else UnifiedRetrieval(self.root, mode="wiki")
        self.inventory = None
        with _cache_lock:
            self.cache = _alibi_caches.get(store)
            if self.cache is None:
                self.cache = _alibi_caches[store] = _AlibiCache()

    def lookup(self, item_id, title, owner, last_seen):
        return self.cache.search(str(self.root), self.revision, item_id, last_seen,
                                 lambda: self._search(title, owner, last_seen))

    def _search(self, title, owner, last_seen):
        if self.inventory is None:
            paths = {
                path: candidate for path, candidate in self.retrieval.inventory().items()
                if path.startswith(("raw/", "wiki/")) and not _in_weekly_folder(path, self.folders)
            }
            self.inventory = DocumentInventory(self.retrieval, paths)
        query = " ".join((title, owner)).strip()
        result = self.retrieval.search(query, lexical_only=True, limit=_ALIBI_LIMIT,
                                       max_scan_files=160, inventory=self.inventory)
        # Retrieval can match query terms independently. Require title overlap
        # before labelling a hit as activity on this action.
        terms = {word for word in _WORDS.findall(_normalized(title)) if len(word) >= 2}
        full_title = " ".join(_WORDS.findall(_normalized(title)))
        hits = []
        for candidate in result.candidates[:_ALIBI_LIMIT]:
            path = candidate.path
            if path not in self.inventory:
                continue
            try:
                header = self.retrieval.read_document(path, limit=8192, resolve_links=False)
                day = _document_day(path, header.excerpt, self.inventory[path])
            except (OSError, ValueError, RuntimeError):
                continue
            text = " ".join(_WORDS.findall(_normalized(
                f"{candidate.title} {candidate.snippet} {header.excerpt}"
            )))
            if day <= last_seen or not full_title or (
                full_title not in text
                and (not terms or sum(term in text for term in terms) * 2 <= len(terms))
            ):
                continue
            hits.append({"path": path, "title": candidate.title,
                         "date": day, "snippet": candidate.snippet})
        hits.sort(key=lambda row: (row["date"], row["path"]), reverse=True)
        return {"status": "activity_detected" if hits else "silent", "count": len(hits), "hits": hits}
