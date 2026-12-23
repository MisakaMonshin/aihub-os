"""Windows handle checks for local, non-reparse paths."""
from contextlib import contextmanager
import ctypes as C
from ctypes import wintypes as W
import msvcrt
import os
from pathlib import Path


kernel = C.WinDLL("kernel32", use_last_error=True)
create_file = kernel.CreateFileW
create_file.argtypes = [W.LPCWSTR, W.DWORD, W.DWORD, W.LPVOID, W.DWORD, W.DWORD, W.HANDLE]
create_file.restype = W.HANDLE
close_handle = kernel.CloseHandle
close_handle.argtypes = [W.HANDLE]
final_path = kernel.GetFinalPathNameByHandleW
final_path.argtypes = [W.HANDLE, W.LPWSTR, W.DWORD, W.DWORD]
final_path.restype = W.DWORD


class FileInfo(C.Structure):
    _fields_ = [
        ("attributes", W.DWORD), ("created", W.FILETIME), ("accessed", W.FILETIME),
        ("modified", W.FILETIME), ("volume", W.DWORD), ("size_high", W.DWORD),
        ("size_low", W.DWORD), ("links", W.DWORD), ("index_high", W.DWORD),
        ("index_low", W.DWORD),
    ]


file_info = kernel.GetFileInformationByHandle
file_info.argtypes = [W.HANDLE, C.POINTER(FileInfo)]
file_info.restype = W.BOOL


@contextmanager
def checked_handle(path, directory):
    # OPEN_REPARSE_POINT, BACKUP_SEMANTICS for directories. Keep ancestor
    # handles open without FILE_SHARE_DELETE while enumerating and reading.
    handle = create_file(
        str(path), 0x80 if directory else 0x80000000, 3 if directory else 1,
        None, 3, 0x00200000 | (0x02000000 if directory else 0), None,
    )
    if handle == W.HANDLE(-1).value:
        raise C.WinError(C.get_last_error())
    try:
        info = FileInfo()
        if not file_info(handle, C.byref(info)):
            raise C.WinError(C.get_last_error())
        if info.attributes & 0x400 or bool(info.attributes & 0x10) != directory:
            raise ValueError("reparse-or-type")
        if not directory and info.links != 1:
            raise ValueError("hard-link")
        target = C.create_unicode_buffer(32768)
        length = final_path(handle, target, len(target), 0)
        if not length or length >= len(target) or not target.value.startswith("\\\\?\\") or target.value[4:] != str(path):
            raise ValueError("resolved-path")
        yield handle, (info.size_high << 32) | info.size_low
    finally:
        close_handle(handle)


@contextmanager
def locked_directory(path):
    if not path.is_absolute() or path.anchor.startswith("\\\\") or ".." in path.parts:
        raise ValueError("unsafe-root")
    if path == path.parent:
        with checked_handle(path, True):
            yield
    else:
        with locked_directory(path.parent), checked_handle(path, True):
            yield


def read_checked(path, maximum):
    with checked_handle(path, False) as (handle, size):
        if size > maximum:
            raise ValueError("oversize")
        # Transfer a duplicate to the CRT, leaving the checked handle owned above.
        import _winapi
        process = _winapi.GetCurrentProcess()
        duplicate = _winapi.DuplicateHandle(process, handle, process, 0, False, 2)
        try:
            descriptor = msvcrt.open_osfhandle(duplicate, os.O_RDONLY | os.O_BINARY)
        except OSError:
            close_handle(duplicate)
            raise
        with os.fdopen(descriptor, "rb") as stream:
            payload = stream.read(maximum + 1)
        if len(payload) != size:
            raise ValueError("unstable-size")
        return payload
