"""Native Windows I/O for review worktrees. Imported only by the Windows writer."""
from __future__ import annotations

import ctypes
import os
import stat
import tempfile
from contextlib import ExitStack, contextmanager
from ctypes import wintypes
from pathlib import Path, PurePosixPath


class _FileInfo(ctypes.Structure):
    _fields_ = [
        ("attributes", wintypes.DWORD),
        ("created", wintypes.FILETIME), ("accessed", wintypes.FILETIME), ("written", wintypes.FILETIME),
        ("volume", wintypes.DWORD), ("size_high", wintypes.DWORD), ("size_low", wintypes.DWORD),
        ("links", wintypes.DWORD), ("index_high", wintypes.DWORD), ("index_low", wintypes.DWORD),
    ]


_kernel = ctypes.WinDLL("kernel32", use_last_error=True)
_open = _kernel.CreateFileW
_open.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                  wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
_open.restype = wintypes.HANDLE
_info = _kernel.GetFileInformationByHandle
_info.argtypes = [wintypes.HANDLE, ctypes.POINTER(_FileInfo)]
_info.restype = wintypes.BOOL
_read = _kernel.ReadFile
_read.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                  wintypes.LPVOID]
_read.restype = wintypes.BOOL
_close = _kernel.CloseHandle
_close.argtypes = [wintypes.HANDLE]
_close.restype = wintypes.BOOL

_OPEN_EXISTING = 3
_SHARE_READ = 1
_READ_ATTRIBUTES = 0x80
_GENERIC_READ = 0x80000000
_BACKUP_SEMANTICS = 0x02000000
_OPEN_REPARSE_POINT = 0x00200000


@contextmanager
def _pinned(path: Path, *, directory: bool):
    # Inspect the opened object itself. Withhold share-write and share-delete
    # until the operation completes, including for all parent directories.
    handle = _open(str(path), _READ_ATTRIBUTES if directory else _GENERIC_READ, _SHARE_READ,
                   None, _OPEN_EXISTING, _OPEN_REPARSE_POINT | _BACKUP_SEMANTICS, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        info = _FileInfo()
        if not _info(handle, ctypes.byref(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        if (info.attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or bool(info.attributes & stat.FILE_ATTRIBUTE_DIRECTORY) != directory
                or not directory and info.links != 1):
            raise OSError("unsafe repair object")
        yield handle, info
    finally:
        _close(handle)


@contextmanager
def _target(root: Path, relative: str, *, create=False):
    parts = PurePosixPath(relative).parts
    if (not root.is_absolute() or len(root.drive) != 2 or not parts
            or any(p in {".", "..", "/"} or "\\" in p or ":" in p or p.endswith((" ", "."))
                   or Path(p).is_reserved() for p in parts)):
        raise OSError("invalid repair path")
    with ExitStack() as stack:
        parent = Path(root.anchor)
        for part in root.parts[1:]:
            parent /= part
            stack.enter_context(_pinned(parent, directory=True))
        for part in parts[:-1]:
            parent /= part
            if create:
                parent.mkdir(exist_ok=True)
            stack.enter_context(_pinned(parent, directory=True))
            try:
                (parent / ".git").lstat()
            except FileNotFoundError:
                continue
            raise OSError("nested repository")
        yield parent / parts[-1]


def _read_file(path, limit):
    with _pinned(path, directory=False) as (handle, info):
        if info.size_high or info.size_low > limit:
            raise ValueError("repair_size_limit")
        data = ctypes.create_string_buffer(limit + 1)
        size = wintypes.DWORD()
        if not _read(handle, data, len(data), ctypes.byref(size), None):
            raise ctypes.WinError(ctypes.get_last_error())
        if size.value != info.size_low:
            raise ValueError("repair_source_changed")
        return data.raw[:size.value].decode(), info.attributes


def read_source(root, relative, limit):
    with _target(root, relative) as path:
        return _read_file(path, limit)


def write_source(root, relative, content, original, limit):
    with _target(root, relative, create=original is None) as path:
        fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".repair-")
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(content.encode())
            if original is None:
                # On Windows rename refuses to overwrite a concurrently created file.
                os.rename(temp, path)
            else:
                if _read_file(path, limit) != original:
                    raise ValueError("repair_source_changed")
                os.replace(temp, path)
        except BaseException:
            Path(temp).unlink(missing_ok=True)
            raise
