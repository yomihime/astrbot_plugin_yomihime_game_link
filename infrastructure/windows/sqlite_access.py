"""Observe Win32 write-open results without creating or modifying a file."""

import stat
from pathlib import Path

from . import fs

_GENERIC_READ_WRITE = 0x80000000 | 0x40000000
_FILE_ADD_FILE = 0x2
_SHARE_READ_WRITE = fs.FILE_SHARE_READ | 0x2


def _open_result(native, path, access, flags):
    handle = fs._handle_value(
        native.CreateFileW(
            str(path), access, _SHARE_READ_WRITE, None, fs.OPEN_EXISTING, flags, None
        )
    )
    if handle is None:
        return native.last_error()
    with fs._Handle(native, handle):
        return 0


def inspect_write_access(path: Path) -> dict[str, int | bool | None]:
    native = fs._Native()
    flags = fs.FILE_FLAG_OPEN_REPARSE_POINT
    facts = {
        "win_db_write": _open_result(native, path, _GENERIC_READ_WRITE, flags),
        "win_dir_add_file": _open_result(
            native, path.parent, _FILE_ADD_FILE, flags | fs.FILE_FLAG_BACKUP_SEMANTICS
        ),
    }
    for suffix in ("journal", "wal", "shm"):
        sidecar = path.with_name(path.name + "-" + suffix)
        key = f"win_{suffix}_write"
        try:
            info = sidecar.lstat()
        except FileNotFoundError:
            facts[key] = -1
            continue
        except OSError as error:
            facts[key] = error.winerror
            continue
        facts[f"{suffix}_readonly"] = bool(
            info.st_file_attributes & stat.FILE_ATTRIBUTE_READONLY
        )
        if stat.S_ISREG(info.st_mode) and not (
            info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            facts[key] = _open_result(native, sidecar, _GENERIC_READ_WRITE, flags)
    return facts
