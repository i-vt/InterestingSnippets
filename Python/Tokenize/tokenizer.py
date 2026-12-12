"""Core tokenization primitives for the json_token_project.

Every object key and scalar value is replaced by a random dashless UUID
(uuid4().hex, 32 chars). A single Tokenizer instance is shared across
all files in a tree, so identical keys/values everywhere map to the
SAME token and the dictionary stays small.
"""

import json
import uuid


class Tokenizer:
    """Walks a JSON tree and replaces every key and scalar with a token."""

    def __init__(self):
        self.dictionary: dict[str, object] = {}  # token -> original value
        self._seen: dict[str, str] = {}          # canonical value -> token

    def _token_for(self, value):
        # Canonical JSON form, so identical values share one token
        # and the string "42" never collides with the number 42.
        canonical = json.dumps(value, ensure_ascii=False)
        token = self._seen.get(canonical)
        if token is None:
            token = uuid.uuid4().hex  # UUID without dashes
            self._seen[canonical] = token
            self.dictionary[token] = value
        return token

    def walk(self, node):
        if isinstance(node, dict):
            return {self._token_for(k): self.walk(v) for k, v in node.items()}
        if isinstance(node, list):
            return [self.walk(item) for item in node]
        # Scalars: str, int, float, bool, None
        return self._token_for(node)


def detokenize(node, dictionary, missing=None):
    """Replace every known token back with its original value."""
    if isinstance(node, dict):
        restored = {}
        for key, value in node.items():
            if key in dictionary:
                restored[dictionary[key]] = detokenize(value, dictionary, missing)
            else:
                if missing is not None:
                    missing.add(key)
                restored[key] = detokenize(value, dictionary, missing)
        return restored
    if isinstance(node, list):
        return [detokenize(item, dictionary, missing) for item in node]
    if isinstance(node, str):
        if node in dictionary:
            return dictionary[node]
        if missing is not None:
            missing.add(node)
        return node
    return node
