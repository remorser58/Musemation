"""The Windows side of host_os.py. Standard library only: ctypes calls the system where os cannot.

Names below an open folder are opened with NtCreateFile relative to that folder's handle, the Windows
counterpart of openat(2). What is opened is the entry itself: a symbolic link or a junction is refused,
never followed. A private file or folder is one whose access list names nobody but its owner, the system
and the administrators, as mode 0600 or 0700 also leaves root in. A process tree is a job object, which
the system itself ends when the last handle to it is gone.
"""
import contextlib
import ctypes
from ctypes import wintypes
from encodings.aliases import aliases
import errno
import functools
import io
import msvcrt
import os
from pathlib import Path
import re
import signal
import socket
import stat as _mode
import subprocess
import sys
import threading
import time
import winreg

__all__ = [
    "DETACH", "Lock", "NotPrivate", "OWN_SESSION", "O_DIRECTORY", "O_NOCTTY", "O_NOFOLLOW", "O_NONBLOCK", "Tree",
    "changeable", "check_private", "command", "copy_access", "create_private", "environment", "exclusive_port",
    "find_aside", "find_chromium", "folder_lock", "launcher", "link", "locked", "memory_writer", "mkdir", "on_stop", "open",
    "plain",
    "private_directory", "project_root", "read_private", "readable", "rename_new", "replace", "replace_file",
    "rmdir", "scandir", "stat", "sync_folder", "top", "unlink", "usable_name", "utf8_streams", "wait_for_stop",
    "which", "write_pipe",
]

_BOOL, _DWORD, _HANDLE, _POINTER, _TEXT = (wintypes.BOOL, wintypes.DWORD, wintypes.HANDLE, ctypes.c_void_p,
                                           wintypes.LPWSTR)


def _library(name, functions, **options):
    """A system library with the types of the functions this file calls."""
    library = ctypes.WinDLL(name, **options)
    for function, (result, *arguments) in functions.items():
        getattr(library, function).restype = result
        getattr(library, function).argtypes = arguments
    return library


_kernel = _library("kernel32", {
    "AssignProcessToJobObject": (_BOOL, _HANDLE, _HANDLE),
    "CloseHandle": (_BOOL, _HANDLE),
    "CreateDirectoryW": (_BOOL, wintypes.LPCWSTR, _POINTER),
    "CreateJobObjectW": (_HANDLE, _POINTER, wintypes.LPCWSTR),
    "CreateMutexW": (_HANDLE, _POINTER, _BOOL, wintypes.LPCWSTR),
    "GetCurrentProcess": (_HANDLE,),
    "GetFileInformationByHandle": (_BOOL, _HANDLE, _POINTER),
    "GetFileInformationByHandleEx": (_BOOL, _HANDLE, ctypes.c_int, _POINTER, _DWORD),
    "GetFinalPathNameByHandleW": (_DWORD, _HANDLE, _TEXT, _DWORD, _DWORD),
    "GetLongPathNameW": (_DWORD, wintypes.LPCWSTR, _TEXT, _DWORD),
    "IsProcessInJob": (_BOOL, _HANDLE, _HANDLE, _POINTER),
    "LocalFree": (_POINTER, _POINTER),
    "OpenProcess": (_HANDLE, _DWORD, _BOOL, _DWORD),
    "PeekNamedPipe": (_BOOL, _HANDLE, _POINTER, _DWORD, _POINTER, _POINTER, _POINTER),
    "QueryInformationJobObject": (_BOOL, _HANDLE, ctypes.c_int, _POINTER, _DWORD, _POINTER),
    "ReleaseMutex": (_BOOL, _HANDLE),
    "SetFileInformationByHandle": (_BOOL, _HANDLE, ctypes.c_int, _POINTER, _DWORD),
    "SetInformationJobObject": (_BOOL, _HANDLE, ctypes.c_int, _POINTER, _DWORD),
    "TerminateProcess": (_BOOL, _HANDLE, wintypes.UINT),
    "WaitForMultipleObjects": (_DWORD, _DWORD, ctypes.POINTER(_HANDLE), _BOOL, _DWORD),
    "WaitForSingleObject": (_DWORD, _HANDLE, _DWORD),
}, use_last_error=True)
_security = _library("advapi32", {
    "ConvertSidToStringSidW": (_BOOL, _POINTER, _POINTER),
    "ConvertStringSecurityDescriptorToSecurityDescriptorW": (_BOOL, wintypes.LPCWSTR, _DWORD, _POINTER, _POINTER),
    "GetAce": (_BOOL, _POINTER, _DWORD, _POINTER),
    "GetSecurityDescriptorControl": (_BOOL, _POINTER, _POINTER, _POINTER),
    "GetSecurityInfo": (_DWORD, _HANDLE, ctypes.c_int, _DWORD, _POINTER, _POINTER, _POINTER, _POINTER, _POINTER),
    "GetTokenInformation": (_BOOL, _HANDLE, ctypes.c_int, _POINTER, _DWORD, _POINTER),
    "OpenProcessToken": (_BOOL, _HANDLE, _DWORD, _POINTER),
    "SetSecurityInfo": (_DWORD, _HANDLE, ctypes.c_int, _DWORD, _POINTER, _POINTER, _POINTER, _POINTER),
}, use_last_error=True)
_native = _library("ntdll", {
    "NtCreateFile": (ctypes.c_long, _POINTER, _DWORD, _POINTER, _POINTER, _POINTER, _DWORD, _DWORD, _DWORD, _DWORD,
                     _POINTER, _DWORD),
    "NtSetInformationFile": (ctypes.c_long, _HANDLE, _POINTER, _POINTER, _DWORD, ctypes.c_int),
    "RtlNtStatusToDosError": (_DWORD, ctypes.c_long),
})


def _check(result):
    if not result:
        raise ctypes.WinError(ctypes.get_last_error())
    return result


class NotPrivate(Exception):
    """Someone else could open or replace a file or folder of ours. The text says what to do."""


# Names below an open folder.

# Windows has no such flags. O_DIRECTORY is a bit that the C runtime does not use, for open() below;
# links are always refused, and no file here blocks on open or becomes a terminal.
O_DIRECTORY, O_NOFOLLOW, O_NONBLOCK, O_NOCTTY = 1 << 28, 0, 0, 0

_DELETE, _READ_ACCESS_LIST, _WRITE_ACCESS_LIST, _WAIT = 0x10000, 0x20000, 0x40000, 0x100000
_LIST, _WRITE_DATA, _TRAVERSE, _READ_ATTRIBUTES, _WRITE_ATTRIBUTES = 0x1, 0x2, 0x20, 0x80, 0x100
_READ, _WRITE = 0x120089, 0x120116  # FILE_GENERIC_READ, FILE_GENERIC_WRITE
_EXISTING, _NEW, _EITHER = 1, 2, 3  # FILE_OPEN, FILE_CREATE, FILE_OPEN_IF
_FOLDER, _ONE_AT_A_TIME, _NO_FOLDER, _ENTRY_ITSELF = 0x1, 0x20, 0x40, 0x200000
_REPARSE_POINT, _NAME_SURROGATE = 0x400, 0x20000000


class _UnicodeString(ctypes.Structure):
    _fields_ = [("length", wintypes.USHORT), ("maximum", wintypes.USHORT), ("text", _POINTER)]


class _ObjectAttributes(ctypes.Structure):
    _fields_ = [("length", _DWORD), ("folder", _HANDLE), ("name", _POINTER), ("attributes", _DWORD),
                ("security", _POINTER), ("quality", _POINTER)]


class _Status(ctypes.Structure):
    _fields_ = [("status", _POINTER), ("information", ctypes.c_size_t)]


def _failed(status, name):
    code = _native.RtlNtStatusToDosError(status)
    return OSError(None, ctypes.FormatError(code).strip(), name, code)


def _extended(path):
    """An absolute path in the form that has no length limit and is taken as it is."""
    path = os.path.abspath(path)
    if path.startswith("\\\\?\\"):
        return path
    return "\\\\?\\UNC\\" + path[2:] if path.startswith("\\\\") else "\\\\?\\" + path


def _handle(name, folder, access, options, disposition=_EXISTING, security=None):
    """A handle to one name in the open folder, or to an absolute path when folder is None."""
    name = os.fspath(name)
    if folder is None:
        if ":" in os.path.splitdrive(os.path.abspath(name))[1]:
            raise OSError(errno.EINVAL, os.strerror(errno.EINVAL), name)  # a stream hidden in another file
        target = "\\??\\" + _extended(name)[4:]
    elif not name or name in (".", "..") or any(sign in name for sign in "\\/:\0"):
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), name)  # no file can have this name
    else:
        target = name
    text = ctypes.create_unicode_buffer(target)
    size = ctypes.sizeof(text) - ctypes.sizeof(ctypes.c_wchar)
    if size > 0xfffc:
        raise OSError(errno.ENAMETOOLONG, os.strerror(errno.ENAMETOOLONG), name)
    string = _UnicodeString(size, size, ctypes.addressof(text))
    attributes = _ObjectAttributes(ctypes.sizeof(_ObjectAttributes), folder, ctypes.addressof(string),
                                   0x40, security, None)  # OBJ_CASE_INSENSITIVE
    handle, status = _HANDLE(), _Status()
    # Others may read, write, rename and delete meanwhile, as they may on macOS and Linux.
    code = _native.NtCreateFile(ctypes.byref(handle), access | _WAIT, ctypes.byref(attributes), ctypes.byref(status),
                                None, 0x80, 7, disposition, options | _ONE_AT_A_TIME, None, 0)
    if code < 0:
        raise _failed(code, name)
    return handle.value


def _reparse(handle):
    """(whether an open entry is a link, whether something else than the filesystem stores its content)."""
    found = (_DWORD * 2)()
    _check(_kernel.GetFileInformationByHandleEx(handle, 9, found, ctypes.sizeof(found)))  # FileAttributeTagInfo
    if not found[0] & _REPARSE_POINT:
        return False, False
    surrogate = bool(found[1] & _NAME_SURROGATE)
    return surrogate, not surrogate


def _identity(handle):
    found = (_DWORD * 13)()  # BY_HANDLE_FILE_INFORMATION
    _check(_kernel.GetFileInformationByHandle(handle, found))
    return found[7], found[11], found[12]  # the volume and the file's index on it


def _reach(name, folder, access, options, disposition=_EXISTING, security=None):
    """Like _handle, and never a link."""
    access |= _READ_ATTRIBUTES  # they say whether it is one
    handle = _handle(name, folder, access, options | _ENTRY_ITSELF, disposition, security)
    try:
        linked, provided = _reparse(handle)
        if linked:
            raise OSError(errno.ELOOP, os.strerror(errno.ELOOP), os.fspath(name))
        if provided:
            # OneDrive, compression and deduplication keep a file's content elsewhere. Only a handle
            # that goes through them reads it.
            content = _handle(name, folder, access, options)
            if _identity(content) != _identity(handle):
                _kernel.CloseHandle(content)
                raise OSError(errno.ELOOP, os.strerror(errno.ELOOP), os.fspath(name))
            handle, content = content, handle
            _kernel.CloseHandle(content)
        return handle
    except BaseException:
        _kernel.CloseHandle(handle)
        raise


def _descriptor(handle):
    try:
        return msvcrt.open_osfhandle(handle, os.O_BINARY | os.O_NOINHERIT)
    except BaseException:
        _kernel.CloseHandle(handle)
        raise


def _at(dir_fd):
    return None if dir_fd is None else msvcrt.get_osfhandle(dir_fd)


def open(path, flags, mode=0o777, *, dir_fd=None):
    """os.open for the ways this program opens a folder or a file. A new file takes the access list its
    folder hands down."""
    if flags & O_DIRECTORY:
        return _descriptor(_reach(path, _at(dir_fd), _LIST | _TRAVERSE | _READ_ACCESS_LIST, _FOLDER))
    access = {os.O_RDONLY: _READ, os.O_WRONLY: _WRITE,
              os.O_RDWR: _READ | _WRITE}[flags & (os.O_WRONLY | os.O_RDWR)]
    if not flags & os.O_CREAT:
        return _descriptor(_reach(path, _at(dir_fd), access, _NO_FOLDER))
    return _descriptor(_reach(path, _at(dir_fd), access | _WRITE_ACCESS_LIST, _NO_FOLDER,
                              _NEW if flags & os.O_EXCL else _EITHER))


def stat(path, *, dir_fd=None, follow_symlinks=False):
    """The status of an entry itself. A junction is a link here, as a symbolic link is."""
    handle = _handle(path, _at(dir_fd), _READ_ATTRIBUTES, _ENTRY_ITSELF)
    fd = _descriptor(handle)
    try:
        info = os.fstat(fd)
        if not _reparse(handle)[0]:
            return info
    finally:
        os.close(fd)
    fields = list(info)
    fields[0] = _mode.S_IFLNK | 0o777
    return os.stat_result(fields, {name: getattr(info, name) for name in ("st_mtime_ns", "st_ctime_ns")})


def _path(handle):
    size = 512
    while True:
        text = ctypes.create_unicode_buffer(size)
        size = _check(_kernel.GetFinalPathNameByHandleW(handle, text, len(text), 0))
        if size < len(text):
            return text.value


class _Entry:
    __slots__ = ("name", "_folder")

    def __init__(self, name, folder):
        self.name, self._folder = name, folder

    def stat(self, *, follow_symlinks=False):
        # The system's own listing leaves out the identity and the number of names.
        return stat(self.name, dir_fd=self._folder)


@contextlib.contextmanager
def scandir(folder):
    """The entries of an open folder. A listing gives names only; each status is asked below the folder."""
    with os.scandir(_path(_at(folder))) as entries:
        yield (_Entry(entry.name, folder) for entry in entries)


def mkdir(path, mode=0o777, *, dir_fd=None):
    _kernel.CloseHandle(_handle(path, _at(dir_fd), _READ_ATTRIBUTES, _FOLDER | _ENTRY_ITSELF, _NEW))


def _remove(path, dir_fd, options):
    handle = _handle(path, _at(dir_fd), _DELETE, options | _ENTRY_ITSELF)
    try:
        # FileDispositionInfoEx: delete, and free the name now rather than with the last handle.
        if not _kernel.SetFileInformationByHandle(handle, 21, ctypes.byref(_DWORD(0x1 | 0x2)), 4):
            code = ctypes.get_last_error()
            if code not in (1, 50, 87):  # ERROR_INVALID_FUNCTION, _NOT_SUPPORTED, _INVALID_PARAMETER
                raise OSError(None, ctypes.FormatError(code).strip(), os.fspath(path), code)
            _check(_kernel.SetFileInformationByHandle(handle, 4, ctypes.byref(ctypes.c_ubyte(1)), 1))
    finally:
        _kernel.CloseHandle(handle)


def unlink(path, *, dir_fd=None):
    _remove(path, dir_fd, _NO_FOLDER)


def rmdir(path, *, dir_fd=None):
    _remove(path, dir_fd, _FOLDER)


def _give_name(source, target, src_dir_fd, dst_dir_fd, access, attempts):
    """Rename or link an entry. attempts are the (information class, flags) to try, best first."""
    handle = _handle(source, _at(src_dir_fd), access, _ENTRY_ITSELF)
    try:
        units = os.fspath(target).encode("utf-16-le", "surrogatepass")
        if not units or any(sign in target for sign in "\\/:\0"):
            raise OSError(errno.EINVAL, os.strerror(errno.EINVAL), target)

        class Information(ctypes.Structure):
            _fields_ = [("flags", _DWORD), ("folder", _HANDLE), ("length", _DWORD),
                        ("name", ctypes.c_ubyte * max(len(units), 8))]

        for kind, flags in attempts:
            information = Information(flags, _at(dst_dir_fd), len(units))
            ctypes.memmove(information.name, units, len(units))
            code = _native.NtSetInformationFile(handle, ctypes.byref(_Status()), ctypes.byref(information),
                                                ctypes.sizeof(information), kind)
            if code >= 0:
                return
            # An older system, or a filesystem without the newer form: STATUS_INVALID_INFO_CLASS,
            # _NOT_IMPLEMENTED, _INVALID_PARAMETER, _INVALID_DEVICE_REQUEST, _NOT_SUPPORTED.
            if code & 0xffffffff not in (0xC0000003, 0xC0000002, 0xC000000D, 0xC0000010, 0xC00000BB):
                break
        raise _failed(code, target)
    finally:
        _kernel.CloseHandle(handle)


def link(source, target, *, src_dir_fd, dst_dir_fd, follow_symlinks=False):
    _give_name(source, target, src_dir_fd, dst_dir_fd, _WRITE_ATTRIBUTES, [(11, 0)])  # FileLinkInformation


def replace(source, target, *, src_dir_fd, dst_dir_fd):
    # FileRenameInformationEx replaces a file others still have open, as rename(2) does.
    _give_name(source, target, src_dir_fd, dst_dir_fd, _DELETE, [(65, 0x1 | 0x2), (10, 1)])


def rename_new(source, target, *, src_dir_fd, dst_dir_fd):
    """Rename in one step and never onto an existing name."""
    _give_name(source, target, src_dir_fd, dst_dir_fd, _DELETE, [(10, 0)])  # FileRenameInformation


def top(path):
    """The top folder of an absolute path, opened, and the names from there to the path."""
    drive, below = os.path.splitdrive(path)
    return open(drive + "\\", O_DIRECTORY), [name for name in re.split(r"[\\/]", below) if name]


@contextlib.contextmanager
def folder_lock(*folders):
    """Hold open folders for one change, against other gateways too. BlockingIOError when one is taken."""
    held = []
    try:
        # A folder cannot be locked itself. A mutex named after its identity stands for it.
        for info in map(os.fstat, folders):
            mutex = _kernel.CreateMutexW(None, False, f"Global\\2api-folder-{info.st_dev:x}-{info.st_ino:x}")
            if not mutex:
                raise BlockingIOError(errno.EAGAIN, "another account holds the folder")
            if _kernel.WaitForSingleObject(mutex, 0) not in (0, 0x80):  # free, or left by a process that ended
                _kernel.CloseHandle(mutex)
                raise BlockingIOError(errno.EAGAIN, "another process holds the folder")
            held.append(mutex)
        yield
    finally:
        for mutex in held:
            _kernel.ReleaseMutex(mutex)
            _kernel.CloseHandle(mutex)


def sync_folder(folder):
    """Nothing to do: NTFS and ReFS write the names in a folder through their own journal, and Windows
    has no call to flush a folder without administrator rights."""


def changeable(info):
    """Whether the file tools may replace a file: not marked read-only and not a program. Whose file it
    is stands in its access list, which copy_access() and the system check when it is replaced."""
    return not info.st_mode & 0o111 and bool(info.st_mode & _mode.S_IWUSR)


_DEVICE = re.compile(r"(?:con|prn|aux|nul|conin\$|conout\$|(?:com|lpt)[0-9\u00b9\u00b2\u00b3])[ .]*(?:\..*)?", re.I)


def usable_name(name):
    """Whether the system lets a plain file have this name. Windows keeps some names for devices."""
    return not _DEVICE.fullmatch(name)


def _folders(*variables):
    return [os.path.normcase(os.path.realpath(os.environ[name])) for name in variables if os.environ.get(name)]


def project_root(path):
    """An absolute path in its normal form, or None for a hidden, system or home folder."""
    if not re.match(r"[A-Za-z]:[\\/]", path) or "\0" in path or ".." in re.split(r"[\\/]", path):
        return None
    path = _plain_path(os.path.normpath(path))
    if path is None:
        return None
    if any(not name or name.startswith(".") for name in path[3:].split("\\")):
        return None  # also the top of a drive
    folded = os.path.normcase(path)
    home = os.path.normcase(os.path.realpath(os.path.expanduser("~")))
    if (home + "\\").startswith(folded + "\\"):
        return None  # the home folder, or one that holds it
    system = _folders("SystemRoot", "ProgramFiles", "ProgramFiles(x86)", "ProgramW6432", "ProgramData")
    return None if any((folded + "\\").startswith(folder + "\\") for folder in system) else path


# Private state.

def _sid(pointer):
    text = _TEXT()
    _check(_security.ConvertSidToStringSidW(pointer, ctypes.byref(text)))
    try:
        return text.value
    finally:
        _kernel.LocalFree(text)


@functools.lru_cache(maxsize=None)
def _user():
    """The security identifier of the account this program runs as."""
    token = _HANDLE()
    _check(_security.OpenProcessToken(_kernel.GetCurrentProcess(), 0x8, ctypes.byref(token)))  # TOKEN_QUERY
    try:
        found = (_POINTER * 64)()
        _check(_security.GetTokenInformation(token, 1, found, ctypes.sizeof(found), ctypes.byref(_DWORD())))
        return _sid(found[0])
    finally:
        _kernel.CloseHandle(token)


_SYSTEM, _ADMINISTRATORS, _OWNER_RIGHTS, _CREATOR_OWNER = "S-1-5-18", "S-1-5-32-544", "S-1-3-4", "S-1-3-0"


class _AccessList(ctypes.Structure):
    _fields_ = [("revision", ctypes.c_ubyte), ("pad", ctypes.c_ubyte), ("size", wintypes.WORD),
                ("count", wintypes.WORD), ("pad2", wintypes.WORD)]


class _AccessEntry(ctypes.Structure):
    _fields_ = [("kind", ctypes.c_ubyte), ("flags", ctypes.c_ubyte), ("size", wintypes.WORD), ("mask", _DWORD),
                ("account", _DWORD)]


@contextlib.contextmanager
def _access(handle, parts):
    """(owner, access list, descriptor) of an open file or folder."""
    owner, entries, descriptor = _POINTER(), _POINTER(), _POINTER()
    code = _security.GetSecurityInfo(handle, 1, parts, ctypes.byref(owner), None, ctypes.byref(entries), None,
                                     ctypes.byref(descriptor))
    if code:
        raise ctypes.WinError(code)
    try:
        yield owner, entries, descriptor
    finally:
        _kernel.LocalFree(descriptor)


def _private(handle):
    """Whether nobody but the owner, the system and the administrators has any access."""
    trusted = {_user(), _SYSTEM, _ADMINISTRATORS}
    with _access(handle, 0x1 | 0x4) as (owner, entries, _):  # the owner and the access list
        if _sid(owner) not in trusted or not entries:  # without a list, everyone has every access
            return False
        trusted |= {_OWNER_RIGHTS, _CREATOR_OWNER}
        for index in range(_AccessList.from_address(entries.value).count):
            found = _POINTER()
            _check(_security.GetAce(entries, index, ctypes.byref(found)))
            entry = _AccessEntry.from_address(found.value)
            if entry.kind in (1, 6, 10, 12):  # these take access away
                continue
            if entry.kind not in (0, 9) or _sid(found.value + _AccessEntry.account.offset) not in trusted:
                return False
        return True


@contextlib.contextmanager
def _private_access(inherited):
    """A security descriptor that keeps everyone else out. inherited is what a folder hands down."""
    entries = "".join(f"(A;{inherited};FA;;;{account})" for account in ("SY", "BA", _user()))
    descriptor = _POINTER()
    _check(_security.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        f"O:{_user()}D:P{entries}", 1, ctypes.byref(descriptor), None))
    try:
        yield descriptor
    finally:
        _kernel.LocalFree(descriptor)


def private_directory(path):
    """Make the folder when it is missing, then require that only its owner can open it."""
    path = os.path.abspath(path)
    if not os.path.lexists(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)

        class Attributes(ctypes.Structure):
            _fields_ = [("length", _DWORD), ("descriptor", _POINTER), ("inherit", _BOOL)]

        with _private_access("OICI") as descriptor:
            attributes = Attributes(ctypes.sizeof(Attributes), descriptor, False)
            if not _kernel.CreateDirectoryW(_extended(path), ctypes.byref(attributes)):
                code = ctypes.get_last_error()
                if code != 183:  # ERROR_ALREADY_EXISTS: another start was faster, so the check below decides
                    raise ctypes.WinError(code)
    try:
        folder = open(path, O_DIRECTORY)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise NotPrivate(f"{path} must be a folder, not a link or a file.") from None
        raise
    try:
        if not _private(_at(folder)):
            raise NotPrivate(f"Other accounts of this computer can open {path}. Choose another folder, or run: "
                             f'icacls "{path}" /inheritance:r /grant:r "*{_user()}:(OI)(CI)F"')
    finally:
        os.close(folder)


def _plain_path(path):
    """The full spelling of an existing path, only if expanding short names resolves it without links."""
    text = ctypes.create_unicode_buffer(32768)
    if not 0 < _kernel.GetLongPathNameW(_extended(path), text, len(text)) < len(text):
        return None
    resolved = os.path.realpath(path)
    return resolved if os.path.normcase(text.value) == os.path.normcase(_extended(resolved)) else None


def plain(path):
    return _plain_path(path) is not None


def _require_private(path, handle, info):
    if not _mode.S_ISREG(info.st_mode) or info.st_nlink != 1 or not _private(handle):
        raise NotPrivate(f"{path} must be a regular file with no other name that only your account can open. "
                         f'To close it to other accounts, run: icacls "{path}" /inheritance:r /grant:r "*{_user()}:F"')
    return info


def _opened(path, access):
    try:
        return _descriptor(_reach(path, None, access, _NO_FOLDER))
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise NotPrivate(f"{path} must be a regular file, not a link.") from None
        raise


def check_private(path):
    """The status of a file, when it is a regular one with a single name that only its owner can open."""
    fd = _opened(path, _READ_ACCESS_LIST)
    try:
        return _require_private(path, _at(fd), os.fstat(fd))
    finally:
        os.close(fd)


def read_private(path, limit):
    """The bytes and the status of a private file of at most limit bytes, never through a link."""
    with os.fdopen(_opened(path, _READ), "rb") as stream:
        info = _require_private(path, _at(stream.fileno()), os.fstat(stream.fileno()))
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise NotPrivate(f"{path} is larger than {limit} bytes.")
    return data, info


def create_private(path):
    """A descriptor to write a new private file. FileExistsError when the name is taken."""
    with _private_access("") as descriptor:
        return _descriptor(_reach(path, None, _WRITE, _NO_FOLDER, _NEW, descriptor))


def copy_access(fd, name, info, *, dir_fd):
    """Give a new file the access of the one it replaces. info is None when it replaces nothing."""
    if info is None:
        return  # the folder has handed its own down
    # Opened for writing as well: who may not change the old file may not replace it either.
    old = _reach(name, _at(dir_fd), _READ_ACCESS_LIST | _WRITE_DATA, _NO_FOLDER)
    try:
        with _access(old, 0x4) as (_, entries, descriptor):
            control = wintypes.WORD()
            _check(_security.GetSecurityDescriptorControl(descriptor, ctypes.byref(control), ctypes.byref(_DWORD())))
            # SE_DACL_PROTECTED: the old file did not take the entries its folder hands down.
            kept = 0x80000000 if control.value & 0x1000 else 0x20000000
            code = _security.SetSecurityInfo(_at(fd), 1, 0x4 | kept, None, None, entries, None)
            if code:
                raise ctypes.WinError(code)
    finally:
        _kernel.CloseHandle(old)


def replace_file(source, target):
    """Put a finished file in the place of another in one step."""
    # A virus scanner or the search index opens a new file for a moment, and Windows does not rename it then.
    until = time.monotonic() + 2
    while True:
        try:
            return os.replace(source, target)
        except PermissionError:
            if time.monotonic() >= until:
                raise
            time.sleep(.02)


class Lock:
    """An exclusive lock on a private file, held until close(). BlockingIOError when it is taken.

    The supervisor of a Tree locks a second part of the file. A lock is free only when both are, so it
    stays taken while processes of a program that ended are still being cleaned up."""

    def __init__(self, path, part=0):
        self.path, self._part = os.path.abspath(path), None
        self._fd = open(path, os.O_RDWR | os.O_CREAT)
        try:
            info = os.fstat(self._fd)
            if not _mode.S_ISREG(info.st_mode) or info.st_nlink != 1 or not _private(_at(self._fd)):
                raise NotPrivate(f"{path} must be your own regular file with no other name.")
            self._take(part)
            self._part = part
            if part == 0:
                self._take(1)
                self._release(1)
        except BaseException:
            self.close()
            raise

    def _take(self, part):
        os.lseek(self._fd, part, os.SEEK_SET)
        try:
            msvcrt.locking(self._fd, msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EDEADLK):
                raise
            raise BlockingIOError(errno.EAGAIN, os.strerror(errno.EAGAIN), self.path) from None

    def _release(self, part):
        os.lseek(self._fd, part, os.SEEK_SET)
        msvcrt.locking(self._fd, msvcrt.LK_UNLCK, 1)

    def fileno(self):
        return self._fd

    def close(self):
        if self._fd is not None:
            if self._part is not None:
                self._release(self._part)
            os.close(self._fd)
            self._fd = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def locked(path):
    """Whether a process holds the lock on an existing file."""
    try:
        Lock(path).close()
    except BlockingIOError:
        return True
    return False


# Processes.

# For a helper that must not get the signals of the console this program runs in, nor open one of its own.
OWN_SESSION = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}
# Starts the command that follows it outside the tree of the caller, with the caller's descriptor 3 as
# its input, and leaves it running.
DETACH = [sys.executable, os.path.abspath(__file__), "--detach"]


class _Limits(ctypes.Structure):
    """JOBOBJECT_EXTENDED_LIMIT_INFORMATION. Only the flags are set."""
    _fields_ = [("times", ctypes.c_int64 * 2), ("flags", _DWORD), ("working_set", ctypes.c_size_t * 2),
                ("processes", _DWORD), ("affinity", ctypes.c_size_t), ("classes", _DWORD * 2),
                ("transfers", ctypes.c_uint64 * 6), ("memory", ctypes.c_size_t * 4)]


def _members(job):
    """The IDs of the running processes of a job."""
    class Members(ctypes.Structure):
        _fields_ = [("assigned", _DWORD), ("listed", _DWORD), ("ids", ctypes.c_size_t * 4096)]

    found = Members()
    if not _kernel.QueryInformationJobObject(job, 3, ctypes.byref(found), ctypes.sizeof(found), None):
        if ctypes.get_last_error() != 234:  # ERROR_MORE_DATA: as many as there is room for
            raise ctypes.WinError(ctypes.get_last_error())
    return list(found.ids[:found.listed])


def _end(job, keep=None):
    """End every process of a job but keep, and wait until they have let go of their files, at most five seconds.

    A job stops listing a process before the process has closed what it held open. Only its handle tells."""
    until = time.monotonic() + 5
    while time.monotonic() < until:
        ending = []
        for process in _members(job):
            handle = process != keep and _kernel.OpenProcess(0x1 | 0x1000 | _WAIT, False, process)  # terminate, query
            if handle:
                ending.append(handle)
        if not ending:
            return
        for handle in ending:
            still = _BOOL()  # the ID may belong to a new process by now
            if _kernel.IsProcessInJob(handle, job, ctypes.byref(still)) and still:
                _kernel.TerminateProcess(handle, 1)
                _kernel.WaitForSingleObject(handle, max(0, int((until - time.monotonic()) * 1000)))
            _kernel.CloseHandle(handle)


class Tree(subprocess.Popen):
    """A helper and everything it starts. They end together, also when this program ends first.

    A supervisor from this file runs in between, in a job object that both hold. It keeps the lock until
    the last process is gone."""

    def __init__(self, argv, lock, *, cwd=None, env=None):
        self._job = _check(_kernel.CreateJobObjectW(None, None))
        try:
            # The system ends the job with its last handle. A child may leave the job only when asked to.
            limits = _Limits(flags=0x2000 | 0x800)
            _check(_kernel.SetInformationJobObject(self._job, 9, ctypes.byref(limits), ctypes.sizeof(limits)))
            os.set_handle_inheritable(self._job, True)
            # Inherit a handle to this process, not its PID, which Windows may reuse.
            owner = _check(_kernel.OpenProcess(_WAIT, True, os.getpid()))
            try:
                startup = subprocess.STARTUPINFO(lpAttributeList={"handle_list": [self._job, owner]})
                super().__init__([sys.executable, os.path.abspath(__file__), "--supervise", str(self._job),
                                  str(owner), lock.path, *argv], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, cwd=cwd, env=env, startupinfo=startup, **OWN_SESSION)
            finally:
                _kernel.CloseHandle(owner)
                os.set_handle_inheritable(self._job, False)
        except BaseException:
            _kernel.CloseHandle(self._job)
            self._job = None
            raise

    def stop(self, *, polite=False, idle=True):
        """End the tree. polite gives the helper time to tidy up after the end of its input. idle says
        that nothing is being written to that input."""
        if self._job is None:
            return
        # Windows cannot ask a process without a window to leave, and one that is ended outright writes
        # nothing down, such as a browser its new sign-in. So the end of the input always asks first.
        if idle and self.poll() is None:
            with contextlib.suppress(OSError, ValueError):
                self.stdin.close()
            with contextlib.suppress(subprocess.TimeoutExpired):
                self.wait(timeout=4)
        with contextlib.suppress(PermissionError):  # it is on its way out by itself
            self.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            self.wait(timeout=5)
        _end(self._job)
        _kernel.CloseHandle(self._job)
        self._job = None


def _supervise(job, owner, lock, argv):
    """Hold the profile lock until all helpers have ended, even if the driver ignores EOF."""
    with Lock(lock, part=1):
        _check(_kernel.AssignProcessToJobObject(job, _kernel.GetCurrentProcess()))
        driver = subprocess.Popen(argv, stdin=sys.stdin, stdout=sys.stdout, stderr=subprocess.DEVNULL)
        try:
            child = _check(_kernel.OpenProcess(_WAIT, False, driver.pid))
            try:
                handles = (_HANDLE * 2)(owner, child)
                if _kernel.WaitForMultipleObjects(len(handles), handles, False, 0xffffffff) == 0xffffffff:
                    raise ctypes.WinError(ctypes.get_last_error())
            finally:
                _kernel.CloseHandle(child)
        finally:
            _kernel.CloseHandle(owner)
            _end(job, keep=os.getpid())
            driver.wait()
    return 0


def _detach(argv):
    flags = OWN_SESSION["creationflags"]
    try:
        subprocess.Popen(argv, stdin=3, stdout=1, stderr=subprocess.DEVNULL,
                         creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB)
    except PermissionError:
        # Not started from a Tree but in a job of someone else that nothing may leave.
        subprocess.Popen(argv, stdin=3, stdout=1, stderr=subprocess.DEVNULL, creationflags=flags)
    return 0


def readable(pipe, seconds):
    """Whether a pipe has bytes to read, or has ended, within the time."""
    until = time.monotonic() + seconds
    while True:
        waiting = _DWORD()
        if (not _kernel.PeekNamedPipe(msvcrt.get_osfhandle(pipe.fileno()), None, 0, None, ctypes.byref(waiting), None)
                or waiting.value):
            return True
        if time.monotonic() >= until:
            return False
        time.sleep(.01)  # a pipe of this kind cannot be waited for


def write_pipe(pipe, data, interrupted):
    """Write all of data. False as soon as interrupted() says to give up, which it is asked meanwhile."""
    failure = []

    def write():
        try:
            pipe.write(data)
            pipe.flush()
        except (OSError, ValueError) as exc:
            failure.append(exc)

    # A write to a full pipe cannot be interrupted. This one ends when the reader does.
    writer = threading.Thread(target=write, daemon=True)
    writer.start()
    writer.join(.1)
    while writer.is_alive():
        if interrupted():
            return False
        writer.join(.1)
    if failure:
        raise failure[0]
    return True


def environment(names):
    """The variables a helper needs, by name, from this program's own, with those Windows programs rely on."""
    system = ("SystemRoot", "SystemDrive", "windir", "ComSpec", "PATHEXT", "TEMP", "TMP", "USERPROFILE",
              "HOMEDRIVE", "HOMEPATH", "USERNAME", "USERDOMAIN", "APPDATA", "LOCALAPPDATA", "ProgramData",
              "ALLUSERSPROFILE", "PUBLIC", "ProgramFiles", "ProgramFiles(x86)", "ProgramW6432", "CommonProgramFiles",
              "CommonProgramFiles(x86)", "CommonProgramW6432", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS")
    return {name: os.environ[name] for name in (*names, *system) if name in os.environ}


def on_stop(handler):
    """Call handler when this program is asked to end, or when its terminal is closed."""
    signal.signal(signal.SIGTERM, handler)
    signal.signal(signal.SIGBREAK, handler)


def wait_for_stop():
    """Wait until a signal handler raises."""
    while True:
        time.sleep(.5)  # a handler runs when the main thread is back from what it waits for


# The person's computer.

def utf8_streams():
    """Read and write UTF-8 on redirected standard streams. Python would use the old code page there."""
    if os.environ.get("PYTHONIOENCODING"):
        return
    for stream, encoding in ((sys.stdin, "utf-8-sig"), (sys.stdout, "utf-8"), (sys.stderr, "utf-8")):
        if isinstance(stream, io.TextIOWrapper) and not stream.isatty():
            stream.reconfigure(encoding=encoding)


def exclusive_port(sock):
    """Before bind: this listener owns its port. SO_REUSEADDR would let a second program share it here."""
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)


def which(name, path=None):
    """Where a program is installed, or None. Unlike shutil.which this never takes a file of the current
    folder, where Windows looks first: that may be a project, and others may write in it."""
    endings = [""] if os.path.splitext(name)[1] else os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(os.pathsep)
    for folder in (os.environ.get("PATH", "") if path is None else os.fspath(path)).split(os.pathsep):
        folder = folder.strip('"')
        for ending in endings if os.path.isabs(folder) else ():
            if os.path.isfile(os.path.join(folder, name + ending)):
                return os.path.join(folder, name + ending)
    return None


def memory_writer(override):
    """Command for the optional conversation recorder. Windows does not use a script's shebang."""
    if override == "off":
        return None
    if override is None:
        folder = Path.home() / ".local" / "bin"
        suffixes = (".exe", ".ts", ".js", ".py", ".cmd", ".bat")
        override = next((str(folder / ("omation-memory" + suffix)) for suffix in suffixes
                         if (folder / ("omation-memory" + suffix)).is_file()), None)
        if override is None:
            return None
    if not os.path.isabs(override) or not os.path.splitdrive(override)[0]:
        raise ValueError("set OMATION_MEMORY_WRITER to an absolute path or off.")
    suffix = Path(override).suffix.lower()
    if suffix == ".py":
        return [sys.executable, override]
    if suffix in (".ts", ".js"):
        bun = which("bun.exe") or which("bun.exe", path=Path.home() / ".bun" / "bin")
        if not bun:
            raise ValueError("install Bun to run the configured memory writer.")
        return [bun, override]
    if suffix in (".bat", ".cmd") and re.search(r"%[^%]+%", override):
        raise ValueError("use a writer path without a %NAME% variable, or use the .ts file directly.")
    if suffix not in (".exe", ".bat", ".cmd"):
        raise ValueError("choose an .exe, .ts, .js, .py, .cmd or .bat memory writer.")
    return [override]


def find_aside():
    """The Aside CLI of this computer, or None: aside.exe on PATH, else where its installer puts it."""
    folder = os.environ.get("ASIDE_CLI_INSTALL_DIR") or os.path.join(os.environ.get("LOCALAPPDATA", ""), "Aside", "CLI")
    return which("aside.exe") or which("aside.exe", os.path.join(folder, "current"))


def _registered(program):
    """Where an installed program says it is: its App Paths entry, for this user and for all."""
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            with contextlib.suppress(OSError):
                with winreg.OpenKey(hive, "SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\App Paths\\" + program, 0,
                                    winreg.KEY_READ | view) as key:
                    yield os.path.expandvars(str(winreg.QueryValueEx(key, None)[0])).strip('"')


def find_chromium():
    """An installed Chromium or Google Chrome, else Microsoft Edge, or None."""
    for program in ("chrome.exe", "chromium.exe", "msedge.exe"):
        for path in (*_registered(program), which(program)):
            if path and os.path.isfile(path):
                return os.path.abspath(path)
    return None


def _python():
    """How a person calls this interpreter: by its short name when that reaches this very one."""
    for name in ("python", "python3"):
        found = which(name)
        with contextlib.suppress(OSError):
            if found and os.path.samefile(found, sys.executable):
                return name
    return sys.executable


def command(*arguments):
    """Use quoting shared by cmd and PowerShell where possible, PowerShell literals otherwise."""
    def quote(word):
        if re.fullmatch(r"[\w.:\\/=@+-]+", word):
            return word
        if any(ch in word for ch in '$`“”„‟') or re.search(r"%[^%]+%", word):
            return "'" + re.sub(r"['‘’‚‛]", r"\g<0>\g<0>", word) + "'"
        return f'"{word}"'

    words = [quote(word) for word in (_python(), *arguments)]
    return ("& " if words[0].startswith(('"', "'")) else "") + " ".join(words)


def launcher(name, python, script):
    """The file name and the bytes of a command that runs a script with this interpreter."""
    python, script = python.replace("%", "%%"), script.replace("%", "%%")
    if (python + script).isascii():
        lines = [f'@"{python}" -B "{script}" %*']
    else:
        # cmd reads each line in the code page its console has by then. So the console is on UTF-8 for the
        # two paths only, as in the activate.bat of a Python venv, and back on its own page for the program.
        page = '"%SystemRoot%\\System32\\chcp.com"'
        utf8 = next(name[2:] for name, codec in aliases.items() if name.startswith("cp") and codec == "utf_8")
        lines = ["@echo off", "setlocal DisableDelayedExpansion",
                 f"for /f \"tokens=2 delims=:.\" %%p in ('{page}') do set \"_launch_page=%%p\"",
                 f"{page} {utf8} >nul", f'set "_launch_python={python}"', f'set "_launch_script={script}"',
                 f"{page} %_launch_page% >nul", '"%_launch_python%" -B "%_launch_script%" %*']
    return name + ".cmd", "\r\n".join([*lines, ""]).encode("utf-8")


if __name__ == "__main__" and sys.argv[1:2] == ["--supervise"]:
    raise SystemExit(_supervise(int(sys.argv[2]), int(sys.argv[3]), sys.argv[4], sys.argv[5:]))
if __name__ == "__main__" and sys.argv[1:2] == ["--detach"]:
    raise SystemExit(_detach(sys.argv[2:]))
