#!/usr/bin/env python3
"""
selective_restore.py — De-tokenize ONLY specific values, file names, or
directory names, leaving everything else tokenized.

Unlike the full `restore` modes of tokenize_tree / tokenize_filenames,
this script restores just the entries you ask for. It never modifies
the dictionary files, so you can run it again later with more values.

Usage
-----
  python3 selective_restore.py VALUE [VALUE ...] [-r ROOT]
      [-d DICTIONARY [-d DICTIONARY ...]]
      [--json] [--files] [--dirs] [--from-file LISTFILE]

  -d is repeatable: pass every dictionary involved (content dictionary
  from tokenize_tree AND name dictionary from tokenize_filenames) —
  they are merged into one lookup, UUID tokens never collide.

Examples
--------
  # Restore just "Alice" and "Berlin" everywhere (JSONs, files, dirs):
  python3 selective_restore.py "Alice" "Berlin" -r . \
      -d tokens_dictionary.json -d filename_dictionary.json

  # Restore only inside JSON files, reading values from a list file:
  python3 selective_restore.py --json -r . -d tokens_dictionary.json \
      --from-file to_restore.txt

  # Restore one directory name AND the number 42 inside JSONs only:
  python3 selective_restore.py "My Documents" 42 -r . --dirs --json \
      -d tokens_dictionary.json -d filename_dictionary.json

How values are matched
----------------------
* Each VALUE is parsed as JSON when possible, otherwise treated as a
  plain string:
      Alice  -> string "Alice"      42     -> number 42
      "42"   -> string "42"         true   -> boolean true
      null   -> null
  So the JSON string "42" and the number 42 stay distinguishable,
  exactly as the tokenizers intended.
* A value is restored wherever its token appears: JSON keys AND values,
  file stems, or directory names — per the --json/--files/--dirs scope
  flags (default: all three).
* Matching is EXACT (whole original). Everything else stays tokenized.
* Keys: when a member's value is restored, its key is revealed too
  (looked up in the full dictionary) so the entry stays readable.
  Pass --no-keys to leave keys tokenized.
* Dictionary files themselves are never de-tokenized or modified.
"""

import argparse
import json
import os
import sys
from pathlib import Path


def split_name(filename: str):
    """Split a FILE name into (stem, extension-with-dot).
    'archive.tar.gz' -> ('archive.tar', '.gz'); '.bashrc' -> ('.bashrc', '')."""
    dot = filename.rfind(".")
    if dot > 0:  # dot at position 0 means a dotfile -> no extension
        return filename[:dot], filename[dot:]
    return filename, ""


def parse_one(text: str):
    """Parse as JSON when possible, else treat as a plain string."""
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def canonical(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def iter_dirs(root):
    """Directories strictly below root, deepest-first (safe renaming)."""
    dirs = []
    for dirpath, dirnames, _ in os.walk(root):
        for name in dirnames:
            path = Path(dirpath, name)
            if not path.is_symlink():
                dirs.append(path)
    dirs.sort(key=lambda p: (-len(p.parts), str(p)))
    return dirs


def iter_json_files(root, dictionary_paths):
    """All *.json under root, excluding the dictionary files and symlinks."""
    dict_resolved = {d.resolve() for d in dictionary_paths}
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(dirnames)
        for name in sorted(filenames):
            if not name.lower().endswith(".json"):
                continue
            path = Path(dirpath, name)
            if path.is_symlink() or path.resolve() in dict_resolved:
                continue
            found.append(path)
    return found


def atomic_write(path: Path, text: str):
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def selective_detokenize(node, full_map, selected_map, reveal_keys=True):
    """Replace tokens found in `selected_map` (and nothing else) with
    their originals. When a member's VALUE is restored, its KEY is
    revealed too via `full_map` so the entry stays readable."""
    if isinstance(node, dict):
        restored = {}
        for key, value in node.items():
            if isinstance(value, str) and value in selected_map:
                # value selected -> restore value, and reveal its key
                new_key = full_map.get(key, key) if reveal_keys else key
                new_key = selected_map.get(key, new_key)
                new_value = selected_map[value]
            else:
                new_key = selected_map.get(key, key)
                new_value = selective_detokenize(value, full_map,
                                                 selected_map, reveal_keys)
            restored[new_key] = new_value
        return restored
    if isinstance(node, list):
        return [selective_detokenize(item, full_map, selected_map, reveal_keys)
                for item in node]
    if isinstance(node, str):
        return selected_map.get(node, node)
    return node


def restore_jsons(root, full_map, selected_map, dictionary_paths, reveal_keys):
    count = 0
    for path in iter_json_files(root, dictionary_paths):
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (json.JSONDecodeError, UnicodeDecodeError, OSError) as exc:
            print(f"  skipped (invalid JSON): {path} — {exc}", file=sys.stderr)
            continue
        restored = selective_detokenize(data, full_map, selected_map, reveal_keys)
        atomic_write(path, json.dumps(restored, ensure_ascii=False, indent=2) + "\n")
        count += 1
    return count


def restore_files(root, dictionaries):
    done, skipped = [], []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(dirnames)
        for name in sorted(filenames):
            path = Path(dirpath, name)
            if path.is_symlink():
                continue
            stem, ext = split_name(name)
            original = dictionaries.get(stem)
            if original is None or not isinstance(original, str):
                continue  # not one of the selected names
            target = path.with_name(original + ext)
            if target.exists():
                skipped.append((path, "target name already exists"))
                continue
            path.rename(target)
            done.append((name, target.name))
    return done, skipped


def restore_dirs(root, dictionaries):
    done, skipped = [], []
    for path in iter_dirs(root):
        original = dictionaries.get(path.name)
        if original is None or not isinstance(original, str):
            continue  # not one of the selected names
        target = path.with_name(original)
        if target.exists():
            skipped.append((path, "target name already exists"))
            continue
        old = path.name
        path.rename(target)
        done.append((old, original))
    return done, skipped


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("values", nargs="*",
                        help="original values/names to restore (each parsed as JSON if possible)")
    parser.add_argument("-r", "--root", default=".",
                        help="directory tree to operate on (default: current directory)")
    parser.add_argument("-d", "--dictionary", action="append", required=True,
                        help="dictionary file(s); repeat -d for each tool's dictionary")
    parser.add_argument("--from-file", dest="from_file",
                        help="text file with one value per line (# starts a comment)")
    parser.add_argument("--json", action="store_true",
                        help="restore inside JSON files (keys and values)")
    parser.add_argument("--files", action="store_true",
                        help="restore file name stems (extensions stay)")
    parser.add_argument("--dirs", action="store_true",
                        help="restore directory names")
    parser.add_argument("--no-keys", dest="no_keys", action="store_true",
                        help="leave JSON keys tokenized even when their value is restored")
    args = parser.parse_args()

    do_json, do_files, do_dirs = args.json, args.files, args.dirs
    if not (do_json or do_files or do_dirs):
        do_json = do_files = do_dirs = True  # default: everywhere

    # --- gather requested originals ---
    selected = [parse_one(v) for v in args.values]
    if args.from_file:
        for line in Path(args.from_file).read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                selected.append(parse_one(line))
    if not selected:
        sys.exit("error: nothing to restore — pass values or --from-file")
    wanted = {canonical(v) for v in selected}

    # --- load + merge dictionaries, keep only selected entries ---
    dictionary_paths = [Path(d) for d in args.dictionary]
    for d in dictionary_paths:
        if not d.exists():
            sys.exit(f"error: dictionary not found: {d}")

    full_map = {}
    token_map = {}
    for d in dictionary_paths:
        for token, original in json.loads(d.read_text(encoding="utf-8")).items():
            full_map[token] = original
            if canonical(original) in wanted:
                token_map[token] = original

    matched = {canonical(v) for v in token_map.values()}
    unmatched = [v for v in selected if canonical(v) not in matched]
    if unmatched:
        print(f"warning: not found in dictionaries (left tokenized): {unmatched}",
              file=sys.stderr)
    if not token_map:
        sys.exit("error: none of the requested values exist in the dictionaries")

    root = Path(args.root)
    print(f"restoring {len(token_map)} token(s) from {len(dictionary_paths)} dictionary(ies)")

    if do_dirs:
        done, skipped = restore_dirs(root, token_map)
        print(f"dirs:   restored {len(done)}")
        for old, new in done[:10]:
            print(f"  {old} -> {new}")
        for path, why in skipped:
            print(f"  skipped: {path} ({why})", file=sys.stderr)

    if do_files:
        done, skipped = restore_files(root, token_map)
        print(f"files:  restored {len(done)}")
        for old, new in done[:10]:
            print(f"  {old} -> {new}")
        for path, why in skipped:
            print(f"  skipped: {path} ({why})", file=sys.stderr)

    if do_json:
        count = restore_jsons(root, full_map, token_map, dictionary_paths,
                              reveal_keys=not args.no_keys)
        print(f"json:   rewrote {count} file(s)")


if __name__ == "__main__":
    main()
