"""Read-only boundary for local project files."""

import os
from pathlib import Path
import stat

from app.config import settings


class UnsafePath(ValueError):
    pass


def inside(path: Path, root: Path) -> bool:
    return path == root or path.is_relative_to(root)


def is_link(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def checked_path(path: Path) -> os.stat_result:
    """Reject reparse points anywhere in the path, including junctions."""
    for parent in reversed(path.parents):
        if is_link(parent.lstat()):
            raise UnsafePath
    info = path.lstat()
    if is_link(info):
        raise UnsafePath
    return info


def project_directory(value: str) -> Path:
    path = Path(value)
    if (
        not path.is_absolute() or path == Path(path.anchor) or ".." in path.parts
        or path.drive.startswith(("\\", "//"))
        or any(":" in part or part.endswith((" ", ".")) or Path(part).is_reserved()
               for part in path.parts[1:])
        or any(part.casefold() in {".ssh", ".aws", ".git", ".gnupg"} for part in path.parts)
    ):
        raise UnsafePath
    if os.name == "nt":
        import ctypes

        # DRIVE_FIXED. Reject mapped shares and removable media before scanning.
        if ctypes.windll.kernel32.GetDriveTypeW(str(path.anchor)) != 3:
            raise UnsafePath
    try:
        if not stat.S_ISDIR(checked_path(path).st_mode):
            raise UnsafePath
        path = path.resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as exc:
        raise UnsafePath from exc

    sensitive = [settings.data_dir.resolve()]
    for name in ("APPDATA", "LOCALAPPDATA", "WINDIR", "ProgramFiles", "ProgramFiles(x86)", "ProgramData"):
        if value := os.environ.get(name):
            sensitive.append(Path(value).resolve())
    if any(inside(path, root) or inside(root, path) for root in sensitive):
        raise UnsafePath
    if path == Path.home().resolve():
        raise UnsafePath
    return path


def _opened_path(fd: int) -> Path:
    if os.name == "nt":
        import ctypes
        import msvcrt
        from ctypes import wintypes

        final_path = ctypes.windll.kernel32.GetFinalPathNameByHandleW
        final_path.argtypes = (wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD)
        final_path.restype = wintypes.DWORD
        buffer = ctypes.create_unicode_buffer(32768)
        length = final_path(msvcrt.get_osfhandle(fd), buffer, len(buffer), 0)
        if not 0 < length < len(buffer):
            raise UnsafePath
        return Path(buffer.value.removeprefix("\\\\?\\"))
    return Path(os.readlink(f"/proc/self/fd/{fd}"))


def read_project_file(path: Path, root: Path, limit: int) -> bytes:
    info = checked_path(path)
    if not inside(path, root) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise UnsafePath
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if (
            _opened_path(stream.fileno()) != path or not stat.S_ISREG(opened.st_mode)
            or not os.path.samestat(info, opened) or opened.st_nlink != 1
        ):
            raise UnsafePath
        return stream.read(limit + 1)
