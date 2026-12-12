#!/usr/bin/env python3
"""
tokenize_tree.py — Recursively find every *.json under a directory tree
and tokenize it IN PLACE, using ONE shared token dictionary for all files.

Usage
-----
  # Tokenize every JSON under ROOT (each file is overwritten in place;
  # one shared dictionary is written to -d):
  python3 tokenize_tree.py tokenize [ROOT] [-d DICTIONARY]

  # Revert every JSON back to its original content:
  python3 tokenize_tree.py restore [ROOT] [-d DICTIONARY]

Examples
--------
  python3 tokenize_tree.py tokenize . -d tokens_dictionary.json
  python3 tokenize_tree.py restore . -d tokens_dictionary.json
  python3 tokenize_tree.py tokenize ./data --exclude .git,node_modules

Notes
-----
* ROOT defaults to the current directory.
* The dictionary file itself is never tokenized or restored.
* One Tokenizer instance is shared across all files, so identical
  values in different files get the same token.
* Invalid JSON files are skipped with a warning; the run continues.
* Writes are atomic (temp file + rename), so a crash never leaves a
  half-written JSON.
* Re-running "tokenize" refuses to overwrite an existing dictionary
  (that would re-tokenize already-tokenized files). Use --force to
  override.
"""

import argparse
import json
import os
import sys
from pathlib import Path

from tokenizer import Tokenizer, detokenize

DEFAULT_DICTIONARY = "tokens_dictionary.json"


def find_json_files(root, dictionary_path, exclude):
    """All *.json files under root, sorted, excluding the dictionary,
    symlinks, and any directory names in `exclude`."""
    dictionary_resolved = dictionary_path.resolve()
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in exclude)
        for name in sorted(filenames):
            if not name.lower().endswith(".json"):
                continue
            path = Path(dirpath, name)
            if path.is_symlink() or path.resolve() == dictionary_resolved:
                continue
            found.append(path)
    return found


def atomic_write(path, text):
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def load_json(path):
    # utf-8-sig transparently handles BOM-prefixed files
    return json.loads(path.read_text(encoding="utf-8-sig"))


def dump_json(data):
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def cmd_tokenize(args):
    root = Path(args.root)
    dictionary_path = Path(args.dictionary)

    if dictionary_path.exists() and not args.force:
        sys.exit(
            f"error: dictionary already exists: {dictionary_path}\n"
            "refusing to tokenize (files may already be tokenized). "
            "Use --force to overwrite the dictionary."
        )

    files = find_json_files(root, dictionary_path, args.exclude)
    tokenizer = Tokenizer()
    processed, failed = [], []

    for path in files:
        try:
            data = load_json(path)
        except (json.JSONDecodeError, UnicodeDecodeError, OSError) as exc:
            failed.append((path, exc))
            continue
        atomic_write(path, dump_json(tokenizer.walk(data)))
        processed.append(path)

    atomic_write(dictionary_path, dump_json(tokenizer.dictionary))

    print(f"tokenized {len(processed)} file(s) "
          f"-> {len(tokenizer.dictionary)} shared dictionary entries")
    for path, exc in failed:
        print(f"  skipped (invalid JSON): {path} — {exc}", file=sys.stderr)
    print(f"dictionary: {dictionary_path}")


def cmd_restore(args):
    root = Path(args.root)
    dictionary_path = Path(args.dictionary)

    if not dictionary_path.exists():
        sys.exit(f"error: dictionary not found: {dictionary_path}")

    dictionary = load_json(dictionary_path)
    files = find_json_files(root, dictionary_path, args.exclude)
    processed, failed = [], []
    missing = set()

    for path in files:
        try:
            data = load_json(path)
        except (json.JSONDecodeError, UnicodeDecodeError, OSError) as exc:
            failed.append((path, exc))
            continue
        atomic_write(path, dump_json(detokenize(data, dictionary, missing)))
        processed.append(path)

    print(f"restored {len(processed)} file(s)")
    if missing:
        preview = ", ".join(sorted(missing)[:5])
        print(f"warning: {len(missing)} unknown token(s) left as-is: {preview}",
              file=sys.stderr)
    for path, exc in failed:
        print(f"  skipped (invalid JSON): {path} — {exc}", file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    t = sub.add_parser("tokenize", help="tokenize all *.json under ROOT in place")
    t.add_argument("root", nargs="?", default=".",
                   help="directory to scan (default: current directory)")
    t.add_argument("-d", "--dictionary", default=DEFAULT_DICTIONARY,
                   help=f"dictionary file (default: {DEFAULT_DICTIONARY})")
    t.add_argument("--exclude", default="",
                   help="comma-separated directory names to skip, e.g. '.git,node_modules'")
    t.add_argument("--force", action="store_true",
                   help="overwrite an existing dictionary")
    t.set_defaults(func=cmd_tokenize)

    r = sub.add_parser("restore", help="revert all *.json under ROOT using the dictionary")
    r.add_argument("root", nargs="?", default=".",
                   help="directory to scan (default: current directory)")
    r.add_argument("-d", "--dictionary", default=DEFAULT_DICTIONARY,
                   help=f"dictionary file (default: {DEFAULT_DICTIONARY})")
    r.add_argument("--exclude", default="",
                   help="comma-separated directory names to skip, e.g. '.git,node_modules'")
    r.set_defaults(func=cmd_restore)

    args = parser.parse_args()
    args.exclude = {e.strip() for e in args.exclude.split(",") if e.strip()}
    args.func(args)


if __name__ == "__main__":
    main()
