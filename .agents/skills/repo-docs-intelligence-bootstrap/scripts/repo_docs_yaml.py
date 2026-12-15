"""Read the portable YAML subset used by Repo Docs templates.

This parser accepts block mappings and sequences, flow lists and maps, and
single-line scalars. Unsupported YAML constructs raise a line-numbered error.
"""

from __future__ import annotations

import json
import re


KEY = r"""(?:[\w.-]+|'(?:[^']|'')*'|"(?:[^"\\]|\\.)*")"""
MAPPING = re.compile(rf"({KEY}):(?:[ \t]+|$)(.*)")
SEQUENCE = re.compile(r"-(?:[ \t]+|$)")
INTEGER = re.compile(r"[-+]?(?:0|[1-9][0-9]*)")
DECIMAL = re.compile(r"[-+]?(?:(?:[0-9]+\.[0-9]*|\.[0-9]+)(?:[eE][-+]?[0-9]+)?|[0-9]+[eE][-+]?[0-9]+)")


def quoted_end(value: str, start: int) -> int:
    quote = value[start]
    index = start + 1
    while index < len(value):
        char = value[index]
        if quote == '"' and char == "\\":
            index += 2
        elif char == quote:
            if quote == "'" and value[index:index + 2] == "''":
                index += 2
            else:
                return index + 1
        else:
            index += 1
    raise ValueError("unterminated quoted scalar")


def flow_end(value: str) -> int:
    closing = ["]" if value.startswith("[") else "}"]
    index = 1
    while index < len(value):
        char = value[index]
        if char in "\"'":
            index = quoted_end(value, index)
            continue
        if char in "[{":
            closing.append("]" if char == "[" else "}")
        elif char in "]}":
            if closing.pop() != char:
                break
            if not closing:
                return index + 1
        index += 1
    raise ValueError("unbalanced flow collection")


def flow_items(value: str) -> list[str]:
    items = []
    start = index = 0
    while index < len(value):
        char = value[index]
        if char in "\"'":
            index = quoted_end(value, index)
            continue
        if char in "[{":
            index += flow_end(value[index:])
            continue
        if char == ",":
            items.append(value[start:index].strip())
            start = index + 1
        index += 1
    last = value[start:].strip()
    if last:
        items.append(last)
    if "" in items:
        raise ValueError("empty flow item")
    return items


def unique_json_mapping(pairs: list[tuple[str, object]]) -> dict:
    mapping = dict(pairs)
    if len(mapping) != len(pairs):
        raise ValueError("duplicate mapping key")
    return mapping


def scalar(value: str) -> object:
    value = value.strip()
    if not value or value.startswith("#"):
        return None
    if value[0] in "\"'[{":
        quoted = value[0] in "\"'"
        end = quoted_end(value, 0) if quoted else flow_end(value)
        suffix = value[end:]
        if suffix and not re.fullmatch(r"\s+(?:#.*)?", suffix):
            raise ValueError("unexpected text after scalar")
        value = value[:end]
        if quoted:
            if value[0] == "'":
                return value[1:-1].replace("''", "'")
            return json.loads(value)
        try:
            return json.loads(value, object_pairs_hook=unique_json_mapping)
        except json.JSONDecodeError:
            items = flow_items(value[1:-1])
            if value[0] == "[":
                return [scalar(item) for item in items]
            result = {}
            for item in items:
                match = MAPPING.fullmatch(item)
                if not match:
                    raise ValueError("expected a flow mapping entry")
                key, raw = match.groups()
                add_mapping(result, key, scalar(raw))
            return result
    value = re.split(r"\s+#", value, maxsplit=1)[0].rstrip()
    if value[0] in "&*!|>" or re.search(r":(?:\s|$)", value):
        raise ValueError("expected a simple scalar (quote commands containing ': ')")
    lowered = value.lower()
    if lowered in {"null", "~"}:
        return None
    if lowered in {"true", "yes", "on", "false", "no", "off"}:
        return lowered in {"true", "yes", "on"}
    if INTEGER.fullmatch(value):
        return int(value)
    if DECIMAL.fullmatch(value):
        return float(value)
    return value


def add_mapping(mapping: dict, raw_key: str, value: object) -> None:
    key = scalar(raw_key) if raw_key[0] in "\"'" else raw_key
    if key in mapping:
        raise ValueError("duplicate mapping key")
    mapping[key] = value


class SimpleYamlParser:
    def __init__(self, text: str) -> None:
        self.lines = []
        for number, line in enumerate(text.lstrip("\ufeff").splitlines(), 1):
            content = line.lstrip()
            if not content or content.startswith("#"):
                continue
            indent = len(line) - len(content)
            if line[:indent] != " " * indent:
                raise ValueError(f"line {number}: indent with spaces")
            self.lines.append((number, indent, content))
        if self.lines and self.lines[0][1:] == (0, "---"):
            self.lines.pop(0)
        if self.lines and self.lines[-1][1:] == (0, "..."):
            self.lines.pop()
        self.position = 0
        self.number = 1

    def current(self) -> tuple[int, str]:
        _, indent, content = self.lines[self.position]
        return indent, content

    def take(self) -> str:
        self.number, _, content = self.lines[self.position]
        self.position += 1
        return content

    def mapping_entry(self, result: dict, content: str, indent: int) -> None:
        match = MAPPING.fullmatch(content)
        if not match:
            raise ValueError("expected a mapping entry")
        key, raw = match.groups()
        value = scalar(raw)
        if (not raw or raw.startswith("#")) and self.position < len(self.lines):
            next_indent, next_content = self.current()
            if next_indent > indent or (next_indent == indent and SEQUENCE.match(next_content)):
                value = self.block(next_indent)
        add_mapping(result, key, value)

    def mapping(self, indent: int, first: str | None = None) -> dict:
        result = {}
        if first is not None:
            self.mapping_entry(result, first, indent)
        while self.position < len(self.lines):
            next_indent, content = self.current()
            if next_indent != indent or SEQUENCE.match(content):
                break
            self.mapping_entry(result, self.take(), indent)
        return result

    def sequence(self, indent: int) -> list:
        result = []
        while self.position < len(self.lines):
            next_indent, content = self.current()
            marker = SEQUENCE.match(content)
            if next_indent != indent or not marker:
                break
            item = self.take()[marker.end():]
            if MAPPING.match(item):
                result.append(self.mapping(indent + marker.end(), item))
            elif (not item or item.startswith("#")) and self.position < len(self.lines) and self.current()[0] > indent:
                result.append(self.block(self.current()[0]))
            else:
                result.append(scalar(item))
        return result

    def block(self, indent: int) -> object:
        content = self.current()[1]
        if SEQUENCE.match(content):
            return self.sequence(indent)
        if MAPPING.match(content):
            return self.mapping(indent)
        return scalar(self.take())

    def parse(self) -> object:
        if not self.lines:
            return None
        try:
            result = self.block(self.current()[0])
            if self.position != len(self.lines):
                number, _, _ = self.lines[self.position]
                self.number = number
                raise ValueError("unexpected indentation or additional document")
            return result
        except (ValueError, RecursionError) as exc:
            raise ValueError(f"line {self.number}: {exc}") from exc


def parse_simple_yaml(text: str) -> object:
    return SimpleYamlParser(text).parse()
