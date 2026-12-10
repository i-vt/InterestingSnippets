#!/usr/bin/env python3
"""Extract attachment(s) from a .eml file.

Usage:
    python3 eml_extract.py email.eml
    python3 eml_extract.py email.eml -o /path/to/dir
    python3 eml_extract.py email.eml -e pdf docx        # only these extensions
    python3 eml_extract.py email.eml --list             # list, don't extract
"""

import argparse
import email
import mimetypes
import os
import sys
from email import policy


def safe_name(name: str) -> str:
    """Make a filename safe to write to disk."""
    name = os.path.basename(name.replace("\\", "/"))  # strip any path tricks
    # keep it simple and portable
    return "".join(c if c.isalnum() or c in " ._-()" else "_" for c in name)


def unique_path(directory: str, filename: str) -> str:
    """Avoid overwriting: report.pdf -> report (1).pdf -> ..."""
    path = os.path.join(directory, filename)
    if not os.path.exists(path):
        return path
    stem, ext = os.path.splitext(filename)
    n = 1
    while os.path.exists(path):
        path = os.path.join(directory, f"{stem} ({n}){ext}")
        n += 1
    return path


def iter_attachments(msg, extensions=None):
    """Yield (filename, decoded_bytes) for each attachment part."""
    for part in msg.walk():
        if part.get_content_maintype() == "multipart":
            continue
        # an attachment has a filename or an attachment disposition
        filename = part.get_filename()
        if not filename and part.get_content_disposition() != "attachment":
            continue
        if extensions:
            ext = os.path.splitext(filename or "")[1].lstrip(".").lower()
            if ext not in extensions:
                continue
        data = part.get_payload(decode=True)
        if data is None:  # e.g. message/rfc822 nested email
            continue
        if not filename:
            ext = mimetypes.guess_extension(part.get_content_type()) or ".bin"
            filename = "unnamed" + ext
        yield safe_name(filename), data


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Extract attachments from an .eml file."
    )
    ap.add_argument("eml", help="path to the .eml file")
    ap.add_argument("-o", "--outdir", default=".",
                    help="output directory (default: current directory)")
    ap.add_argument("-e", "--ext", nargs="+", metavar="EXT",
                    help="only extract these extensions (e.g. -e pdf docx)")
    ap.add_argument("--list", action="store_true",
                    help="list attachments without extracting")
    args = ap.parse_args()

    if not os.path.isfile(args.eml):
        print(f"error: no such file: {args.eml}", file=sys.stderr)
        return 2

    with open(args.eml, "rb") as f:
        msg = email.message_from_binary_file(f, policy=policy.default)

    extensions = [e.lstrip(".").lower() for e in args.ext] if args.ext else None
    found = list(iter_attachments(msg, extensions))

    if not found:
        print("no matching attachments found", file=sys.stderr)
        return 1

    if args.list:
        for filename, data in found:
            print(f"{len(data):>10} bytes  {filename}")
        return 0

    os.makedirs(args.outdir, exist_ok=True)
    for filename, data in found:
        path = unique_path(args.outdir, filename)
        with open(path, "wb") as out:
            out.write(data)
        print(f"saved {path} ({len(data)} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
