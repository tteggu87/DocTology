"""Token windows over a canonical chunk. Offsets refer to unchanged Python text."""
from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass


@dataclass(frozen=True)
class Window:
    start: int
    end: int
    tokens: int


def token_windows(text: str, tokenizer, prefix: str, limit: int, *, overlap: int = 48) -> Iterator[Window]:
    """Reserve space for the prefix and specials and check each retokenized slice.

    The tokenizer must be an unpadded, untruncated private copy. Character
    boundaries can move when a subword is tokenized without its left context.
    """
    if limit <= 0 or overlap < 0 or tokenizer.truncation or tokenizer.padding:
        raise ValueError("Expected a positive token budget and an unrestricted tokenizer")
    if not text:
        return
    start = 0
    while start < len(text):
        # Bound tokenization work on pathological long lines. Grow the probe
        # only if the text contains unusually few tokens (e.g. whitespace).
        stop = min(len(text), start + max(2048, limit * 6))
        while True:
            encoded = tokenizer.encode(prefix + text[start:stop])
            if len(encoded.ids) > limit or stop == len(text):
                break
            stop = min(len(text), start + 2 * (stop - start))
        while len(encoded.ids) > limit:
            # Positions for special tokens are (0, 0). Conservatively reserve
            # the trailing specials even for tokenizers without a leading CLS.
            offsets = encoded.offsets
            last = len(offsets)
            while last and offsets[last - 1] == (0, 0):
                last -= 1
            budget = limit - (len(offsets) - last)
            cut = max((end for _, end in offsets[:max(0, budget)]), default=0) - len(prefix)
            stop = min(stop - 1, start + cut)
            if stop <= start:
                raise ValueError("The prefix and at least one character must fit the token budget")
            encoded = tokenizer.encode(prefix + text[start:stop])
        yield Window(start, stop, len(encoded.ids))
        if stop == len(text):
            return
        offsets = [a - len(prefix) for a, b in encoded.offsets if b > len(prefix)]
        shared = min(overlap, len(offsets) // 4)
        next_start = start + offsets[-shared] if shared else stop
        start = next_start if start < next_start < stop else stop


@dataclass(frozen=True)
class PassageRef:
    """A hint, never an excerpt. Recheck bytes before converting to character positions."""
    start: int
    stop: int
    digest: str

    def center(self, raw: bytes) -> int | None:
        import hashlib
        if not 0 <= self.start < self.stop <= len(raw):
            return None
        data = raw[self.start:self.stop]
        if hashlib.sha256(data).hexdigest() != self.digest:
            return None
        try:
            return len(raw[:self.start].decode()) + len(data.decode()) // 2
        except UnicodeDecodeError:
            return None
