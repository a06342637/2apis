"""Check JSON nesting without the native decoder's recursive stack."""

from __future__ import annotations

import json
import re

_STRUCTURAL = re.compile(r'["\\{}\[\]]')


class JsonNestingTooDeep(ValueError):
    """The document exceeds the configured container depth."""


def check_json_depth(text: str, *, max_depth: int) -> None:
    """Inspect punctuation outside strings; leave full syntax validation to json.loads."""
    depth = 0
    in_string = False
    escaped = -1
    for token in _STRUCTURAL.finditer(text):
        index = token.start()
        if index == escaped:
            continue
        char = text[index]
        if char == '"':
            in_string = not in_string
        elif in_string:
            if char == "\\":
                escaped = index + 1
        elif char in "{[":
            depth += 1
            if depth > max_depth:
                raise JsonNestingTooDeep("JSON nesting is too deep")
        else:  # The remaining structural characters close an object or array.
            depth -= 1
            if depth < 0:
                raise json.JSONDecodeError("Unmatched closing delimiter", text, index)
