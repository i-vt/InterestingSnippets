#!/usr/bin/env python3
"""
tokenize_filenames.py — Recursively rename every FILE and DIRECTORY under
a directory tree to a UUID token, keeping ONLY file extensions, with one
shared dictionary to revert the original names.

Usage
-----
  # Rename everything under ROOT:
  #   directories -> bare UUID (whole name tokenized, no extension kept)
  #   files       -> UUID + original extension
  python3 tokenize_filenames.py tokenize [ROOT] [-d filename_dictionary.json]

  # Revert original names using the dictionary:
  python3 tokenize_filenames.py restore [ROOT] [-d filename_dictionary.json]

Examples
--------
  python3 tokenize_filenames.py tokenize ./data -d data/filename_dictionary.json
  python3 tokenize_filenames.py restore ./data -d data/filename_dictionary.json
  python3 tokenize_filenames.py tokenize . --exclude-dirs .git,node_modules,.venv

What it does
------------
  dir  "My Documents"              ->  "3a9d...f4"
  dir  "config.d"                  ->  "8c2e...b7"   (dirs: no extension kept)
  file "Quarterly Report 2024.json"->  "9f2c...e1.json"
  file "archive.tar.gz"            ->  "7a1b...c3.gz" (last extension only)
  file "README"                    ->  "4d8e...a2"    (no extension to keep)

* One dictionary for everything: token -> original name (file stem or
  full directory name). Directory and file names live in the same
  per-parent namespace, so sharing it is safe.
* Directories are renamed DEEPEST FIRST, then files — so renames never
  invalidate paths still to be processed. The ROOT directory itself is
  never renamed.
* Identical names in different directories share the same token.
* Symlinks are never renamed.
* The dictionary file itself is never renamed.
* --exclude-dirs protects directory NAMES (e.g. .git) while their
  contents are still processed; --exclude-files skips files by name.
* Re-running "tokenize" refuses to overwrite an existing dictionary.
  Use --force to override.
* A rename is skipped (with a warning) if the target name already
  exists in the same directory.
"""

import argparse
import json
import os
import sys
import uuid
from pathlib import Path

DEFAULT_DICTIONARY = "filename_dictionary.json"


class NameTokenizer:
    """Gives each unique name a stable dashless-UUID token."""

    def __init__(self):
        self.dictionary: dict[str, str] = {}  # token -> original name
        self._seen: dict[str, str] = {}       # original name -> token

    def token_for(self, name: str) -> str:
        token = self._seen.get(name)
        if token is None:
            token = uuid.uuid4().hex  # UUID without dashes
            self._seen[name] = token
            self.dictionary[token] = name
        return token


def split_name(filename: str):
    """Split a FILE name into (stem, extension-with-dot).
    'archive.tar.gz' -> ('archive.tar', '.gz'); '.bashrc' -> ('.bashrc', '')."""
    dot = filename.rfind(".")
    if dot > 0:  # dot at position 0 means a dotfile -> no extension
        return filename[:dot], filename[dot:]
    return filename, ""


def iter_dirs(root, exclude_names):
    """Directories strictly BELOW root, deepest-first, so renames never
    break paths that are still waiting to be processed."""
    dirs = []
    for dirpath, dirnames, _ in os.walk(root):
        for name in dirnames:
            path = Path(dirpath, name)
            if name in exclude_names or path.is_symlink():
                continue
            dirs.append(path)
    dirs.sort(key=lambda p: (-len(p.parts), str(p)))
    return dirs


def iter_files(root, dictionary_path, exclude_names):
    """Every candidate file under root, sorted, excluding the dictionary
    file, symlinks, and any names in exclude_names."""
    dictionary_resolved = dictionary_path.resolve()
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(dirnames)
        for name in sorted(filenames):
            if name in exclude_names:
                continue
            path = Path(dirpath, name)
            if path.is_symlink() or path.resolve() == dictionary_resolved:
                continue
            found.append(path)
    return found


def atomic_write(path: Path, text: str):
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def rename(path, new_name, done, skipped):
    target = path.with_name(new_name)
    if target.exists():
        skipped.append((path, "target name already exists"))
        return
    old = path.name
    path.rename(target)
    done.append((old, new_name))


def cmd_tokenize(args):
    root = Path(args.root)
    dictionary_path = Path(args.dictionary)

    if dictionary_path.exists() and not args.force:
        sys.exit(
            f"error: dictionary already exists: {dictionary_path}\n"
            "refusing to rename (files may already be tokenized). "
            "Use --force to overwrite the dictionary."
        )

    tokenizer = NameTokenizer()
    dirs_done, files_done, skipped = [], [], []

    # 1) directories, deepest first;  2) then files
    for path in iter_dirs(root, args.exclude_dirs):
        rename(path, tokenizer.token_for(path.name), dirs_done, skipped)
    for path in iter_files(root, dictionary_path, args.exclude_files):
        stem, ext = split_name(path.name)
        rename(path, tokenizer.token_for(stem) + ext, files_done, skipped)

    atomic_write(dictionary_path,
                 json.dumps(tokenizer.dictionary, ensure_ascii=False, indent=2) + "\n")

    print(f"renamed {len(dirs_done)} directorie(s) + {len(files_done)} file(s) "
          f"-> {len(tokenizer.dictionary)} dictionary entries")
    for old, new in (dirs_done + files_done)[:10]:
        print(f"  {old} -> {new}")
    if len(dirs_done) + len(files_done) > 10:
        print(f"  ... and {len(dirs_done) + len(files_done) - 10} more")
    for path, why in skipped:
        print(f"  skipped: {path} ({why})", file=sys.stderr)
    print(f"dictionary: {dictionary_path}")


def cmd_restore(args):
    root = Path(args.root)
    dictionary_path = Path(args.dictionary)

    if not dictionary_path.exists():
        sys.exit(f"error: dictionary not found: {dictionary_path}")

    dictionary = json.loads(dictionary_path.read_text(encoding="utf-8"))
    dirs_done, files_done, skipped = [], [], []

    # directories deepest-first (same order as tokenize), then files
    for path in iter_dirs(root, args.exclude_dirs):
        original = dictionary.get(path.name)  # dirs: full name was tokenized
        if original is None:
            continue
        rename(path, original, dirs_done, skipped)
    for path in iter_files(root, dictionary_path, args.exclude_files):
        stem, ext = split_name(path.name)
        original = dictionary.get(stem)       # files: stem was tokenized
        if original is None:
            continue
        rename(path, original + ext, files_done, skipped)

    print(f"restored {len(dirs_done)} directorie(s) + {len(files_done)} file(s)")
    for old, new in (dirs_done + files_done)[:10]:
        print(f"  {old} -> {new}")
    if len(dirs_done) + len(files_done) > 10:
        print(f"  ... and {len(dirs_done) + len(files_done) - 10} more")
    for path, why in skipped:
        print(f"  skipped: {path} ({why})", file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    t = sub.add_parser("tokenize", help="rename all dirs/files under ROOT to UUID tokens")
    t.add_argument("root", nargs="?", default=".",
                   help="directory to scan (default: current directory)")
    t.add_argument("-d", "--dictionary", default=DEFAULT_DICTIONARY,
                   help=f"dictionary file (default: {DEFAULT_DICTIONARY})")
    t.add_argument("--exclude-dirs", default="",
                   help="comma-separated directory names to leave untouched, "
                        "e.g. '.git,node_modules,.venv'")
    t.add_argument("--exclude-files", default="",
                   help="comma-separated file names to leave untouched, "
                        "e.g. 'tokenize_filenames.py'")
    t.add_argument("--force", action="store_true",
                   help="overwrite an existing dictionary")
    t.set_defaults(func=cmd_tokenize)

    r = sub.add_parser("restore", help="revert original names using the dictionary")
    r.add_argument("root", nargs="?", default=".",
                   help="directory to scan (default: current directory)")
    r.add_argument("-d", "--dictionary", default=DEFAULT_DICTIONARY,
                   help=f"dictionary file (default: {DEFAULT_DICTIONARY})")
    r.add_argument("--exclude-dirs", default="",
                   help="comma-separated directory names to leave untouched")
    r.add_argument("--exclude-files", default="",
                   help="comma-separated file names to leave untouched")
    r.set_defaults(func=cmd_restore)

    args = parser.parse_args()
    args.exclude_dirs = {e.strip() for e in args.exclude_dirs.split(",") if e.strip()}
    args.exclude_files = {e.strip() for e in args.exclude_files.split(",") if e.strip()}
    args.func(args)


if __name__ == "__main__":
    main()
