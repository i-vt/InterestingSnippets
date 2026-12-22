#!/usr/bin/env python3
"""Create, read and enumerate Windows .lnk shortcuts using only the stdlib.

Implements the MS-SHLLINK binary format (Shell Link) directly:
writing (ShellLinkHeader + LinkInfo + StringData + ExtraData) and the
reading needed to copy variables from one shortcut into another.

No LinkTargetIDList is emitted; Windows resolves links via LinkInfo.
"""
import os
import re
import struct

_LNK_CLSID = bytes.fromhex("0114020000000000c000000000000046")

# LinkFlags bits (MS-SHLLINK 2.1.1)
_HAS_ID_LIST     = 0x01
_HAS_LINK_INFO   = 0x02
_HAS_NAME        = 0x04
_HAS_REL_PATH    = 0x08
_HAS_WORKING_DIR = 0x10
_HAS_ARGUMENTS   = 0x20
_HAS_ICON        = 0x40
_IS_UNICODE      = 0x80

# ShowCommand values (MS-SHLLINK 2.1.1)
SW_SHOWNORMAL = 1
SW_SHOWMAXIMIZED = 3
SW_SHOWMINNOACTIVE = 7


def _ansi(s: str) -> bytes:
    try:
        return s.encode("mbcs")          # Windows ANSI codepage
    except LookupError:
        return s.encode("latin-1")       # fallback for non-Windows hosts


def _decode_ansi(b: bytes) -> str:
    try:
        return b.decode("mbcs", "replace")
    except LookupError:
        return b.decode("cp1252", "replace")


def _u16le(s: str) -> bytes:
    data = s.encode("utf-16-le")
    return struct.pack("<H", len(data) // 2) + data


def _read_utf16z(data: bytes, pos: int) -> str:
    end = pos
    while end + 1 < len(data) and (data[end] or data[end + 1]):
        end += 2
    return data[pos:end].decode("utf-16-le", "replace")


def _read_ansiz(data: bytes, pos: int) -> str:
    end = data.index(b"\x00", pos)
    return _decode_ansi(data[pos:end])


def _link_info(target: str) -> bytes:
    """LinkInfo with VolumeIDAndLocalBasePath (ANSI strings, header 0x1C)."""
    label = b"\x00"  # empty volume label
    volume_id = struct.pack("<IIII", 16 + len(label), 3, 0, 0x10) + label
    base = _ansi(target) + b"\x00"
    suffix = b"\x00"
    header_size = 0x1C
    vol_off = header_size
    base_off = vol_off + len(volume_id)
    suffix_off = base_off + len(base)
    size = suffix_off + len(suffix)
    return (struct.pack("<IIIIIII", size, header_size, 1,
                        vol_off, base_off, 0, suffix_off)
            + volume_id + base + suffix)


def _link_info_target(data: bytes, off: int, wide: bool) -> str:
    """Extract the target path from a LinkInfo block (best effort)."""
    (_size, header_size, info_flags,
     _vol_off, base_off, net_off, _suffix_off) = struct.unpack_from("<IIIIIII", data, off)
    if info_flags & 0x01:  # VolumeIDAndLocalBasePath
        if wide and header_size >= 0x24:  # LinkInfo version 2: unicode offsets
            base_u, = struct.unpack_from("<I", data, off + 28)
            return _read_utf16z(data, off + base_u)
        if base_off:
            return _read_ansiz(data, off + base_off)
    elif info_flags & 0x02 and net_off:  # CommonNetworkRelativeLink (UNC)
        _netflags, dev_off, _nettype = struct.unpack_from("<III", data, off + net_off)
        if dev_off == 0x14:
            dev_u, = struct.unpack_from("<I", data, off + net_off + 16)
            return _read_utf16z(data, off + net_off + dev_u)
        if dev_off:
            return _read_ansiz(data, off + net_off + dev_off)
    return ""


def create_shortcut(target, lnk_path, *, arguments="", work_dir="",
                    icon="", icon_index=0, description=""):
    """Write a .lnk file pointing at *target* (local drive path)."""
    if not re.match(r"^[A-Za-z]:\\", target):
        raise ValueError("target must be an absolute path with a drive letter")
    if not os.path.isabs(lnk_path):
        raise ValueError("lnk_path must be absolute")

    flags = _HAS_LINK_INFO | _IS_UNICODE
    if description: flags |= _HAS_NAME
    if work_dir:    flags |= _HAS_WORKING_DIR
    if arguments:   flags |= _HAS_ARGUMENTS
    if icon:        flags |= _HAS_ICON

    header = (
        struct.pack("<I", 0x4C) + _LNK_CLSID +     # header size + LinkCLSID
        struct.pack("<I", flags) +                  # LinkFlags
        struct.pack("<I", 0) +                      # FileAttributes
        struct.pack("<QQQ", 0, 0, 0) +              # Creation/Access/Write FILETIMEs
        struct.pack("<I", 0) +                      # FileSize
        struct.pack("<i", icon_index) +
        struct.pack("<I", SW_SHOWNORMAL) +
        struct.pack("<H", 0) +                      # HotKey
        struct.pack("<H", 0) + struct.pack("<II", 0, 0)  # reserved
    )
    assert len(header) == 76, len(header)

    body = bytearray(header)
    body += _link_info(target)
    if description: body += _u16le(description)
    if work_dir:    body += _u16le(work_dir)
    if arguments:   body += _u16le(arguments)
    if icon:        body += _u16le(icon)
    body += struct.pack("<I", 0)                    # ExtraData TerminalBlock

    with open(lnk_path, "wb") as f:
        f.write(body)


def read_shortcut(lnk_path):
    """Read all variables from an existing .lnk file.

    Returns a dict: target, arguments, work_dir, icon, icon_index,
    description, show_cmd. Use it to copy variables between shortcuts:

        props = read_shortcut(r"C:\\old.lnk")
        create_shortcut(props["target"], r"C:\\new.lnk",
                        **{k: v for k, v in props.items()
                           if k not in ("target", "show_cmd")})
    """
    with open(lnk_path, "rb") as f:
        data = f.read()
    if len(data) < 0x4C or struct.unpack_from("<I", data, 0)[0] != 0x4C:
        raise ValueError(f"{lnk_path}: not a Shell Link (.lnk) file")

    flags, = struct.unpack_from("<I", data, 20)
    icon_index, = struct.unpack_from("<i", data, 56)
    show_cmd, = struct.unpack_from("<I", data, 60)
    wide = bool(flags & _IS_UNICODE)

    off = 0x4C
    target = ""
    if flags & _HAS_ID_LIST:
        idlist_size, = struct.unpack_from("<H", data, off)
        off += 2 + idlist_size
    if flags & _HAS_LINK_INFO:
        info_size, = struct.unpack_from("<I", data, off)
        target = _link_info_target(data, off, wide)
        off += info_size

    def read_str():
        nonlocal off
        n, = struct.unpack_from("<H", data, off)
        off += 2
        if wide:
            s = data[off:off + 2 * n].decode("utf-16-le", "replace")
            off += 2 * n
        else:
            s = _decode_ansi(data[off:off + n])
            off += n
        return s

    description = read_str() if flags & _HAS_NAME else ""
    if flags & _HAS_REL_PATH:
        read_str()                                   # RelativePath: skipped
    work_dir = read_str() if flags & _HAS_WORKING_DIR else ""
    arguments = read_str() if flags & _HAS_ARGUMENTS else ""
    icon = read_str() if flags & _HAS_ICON else ""

    return {
        "target": target,
        "arguments": arguments,
        "work_dir": work_dir,
        "icon": icon,
        "icon_index": icon_index,
        "description": description,
        "show_cmd": show_cmd,
    }


def find_shortcuts(directory, recursive=False):
    """Yield paths of .lnk files in *directory*.

    With recursive=True, subdirectories are searched as well.
    """
    if recursive:
        for root, _dirs, files in os.walk(directory):
            for name in sorted(files):
                if name.lower().endswith(".lnk"):
                    yield os.path.join(root, name)
    else:
        with os.scandir(directory) as entries:
            hits = [e.path for e in entries
                    if e.is_file() and e.name.lower().endswith(".lnk")]
        yield from sorted(hits)


if __name__ == "__main__":
    here = os.path.dirname(os.path.abspath(__file__))
    demo = os.path.join(here, "myapp.lnk")
    create_shortcut(
        r"C:\Program Files\MyApp\myapp.exe", demo,
        arguments="--start-minimized",
        work_dir=r"C:\Program Files\MyApp",
        icon=r"C:\Program Files\MyApp\app.ico",
        description="Launch MyApp",
    )

    # 1. copy variables from an existing shortcut
    props = read_shortcut(demo)
    print("read back:", props)
    clone = os.path.join(here, "myapp-clone.lnk")
    create_shortcut(props["target"], clone,
                    **{k: v for k, v in props.items()
                       if k not in ("target", "show_cmd")})
    print("cloned to:", clone)

    # 2. enumerate .lnk files
    for path in find_shortcuts(here, recursive=True):
        print("found:", path)
