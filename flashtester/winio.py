"""Thin ctypes layer over the Win32 calls the tester needs: drive discovery,
unbuffered file/volume I/O, volume locking, and a few shell helpers."""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import struct
import unicodedata
import subprocess
import sys
from dataclasses import dataclass, field

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 1
FILE_SHARE_WRITE = 2
CREATE_ALWAYS = 2
OPEN_EXISTING = 3
FILE_FLAG_NO_BUFFERING = 0x20000000
FILE_FLAG_WRITE_THROUGH = 0x80000000
DRIVE_REMOVABLE = 2
ERROR_DISK_FULL = 112
ERROR_HANDLE_DISK_FULL = 39
ERROR_WRITE_PROTECT = 19
# Errors that mean "the device is gone", not "this part of the card is bad".
DISCONNECT_ERRORS = {
    15,    # ERROR_INVALID_DRIVE
    21,    # ERROR_NOT_READY
    55,    # ERROR_DEV_NOT_EXIST
    433,   # ERROR_NO_SUCH_DEVICE
    1006,  # ERROR_FILE_INVALID (volume was dismounted or changed underneath us)
    1110,  # ERROR_MEDIA_CHANGED
    1112,  # ERROR_NO_MEDIA_IN_DRIVE
    1167,  # ERROR_DEVICE_NOT_CONNECTED
    1617,  # ERROR_DEVICE_REMOVED
}

IOCTL_STORAGE_QUERY_PROPERTY = 0x002D1400
IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS = 0x00560000
IOCTL_DISK_GET_DRIVE_GEOMETRY_EX = 0x000700A0
IOCTL_DISK_GET_LENGTH_INFO = 0x0007405C
IOCTL_DISK_IS_WRITABLE = 0x00070024
FSCTL_LOCK_VOLUME = 0x00090018
FSCTL_UNLOCK_VOLUME = 0x0009001C
FSCTL_DISMOUNT_VOLUME = 0x00090020
FSCTL_ALLOW_EXTENDED_DASD_IO = 0x00090083
FSCTL_GET_RETRIEVAL_POINTERS = 0x00090073
FSCTL_SET_COMPRESSION = 0x0009C040

INVALID_HANDLE = ctypes.c_void_p(-1).value

k32.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p, wt.DWORD, wt.DWORD, wt.HANDLE]
k32.CreateFileW.restype = ctypes.c_void_p
k32.WriteFile.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
k32.ReadFile.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
k32.CloseHandle.argtypes = [ctypes.c_void_p]
k32.SetFilePointerEx.argtypes = [ctypes.c_void_p, ctypes.c_longlong, ctypes.POINTER(ctypes.c_longlong), wt.DWORD]
k32.DeviceIoControl.argtypes = [ctypes.c_void_p, wt.DWORD, ctypes.c_void_p, wt.DWORD, ctypes.c_void_p, wt.DWORD,
                                ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
k32.VirtualAlloc.argtypes = [ctypes.c_void_p, ctypes.c_size_t, wt.DWORD, wt.DWORD]
k32.VirtualAlloc.restype = ctypes.c_void_p
k32.VirtualFree.argtypes = [ctypes.c_void_p, ctypes.c_size_t, wt.DWORD]
k32.GetDriveTypeW.argtypes = [wt.LPCWSTR]
k32.GetDiskFreeSpaceExW.argtypes = [wt.LPCWSTR, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
k32.GetVolumeInformationW.argtypes = [wt.LPCWSTR, wt.LPWSTR, wt.DWORD, ctypes.c_void_p, ctypes.c_void_p,
                                      ctypes.c_void_p, wt.LPWSTR, wt.DWORD]


class WinIOError(OSError):
    def __str__(self) -> str:                # the message already names the Windows error
        return self.strerror or super().__str__()


def clean_text(s: str) -> str:
    """Text from a card or typed by the user, safe to show: control and invisible formatting characters
    (which could make text display reversed or hidden) are dropped."""
    return "".join(ch for ch in str(s) if unicodedata.category(ch) not in ("Cc", "Cf", "Cs", "Co", "Zl", "Zp"))


def describe(e: BaseException) -> str:
    """An error as plain text for people: no Python labels such as "[Errno 5]" or "[WinError 5]"."""
    if isinstance(e, WinIOError):
        return str(e)
    if isinstance(e, OSError) and e.strerror:
        text = e.strerror.rstrip(".")
        if e.filename:
            text += f": {clean_text(e.filename)}"
        code = getattr(e, "winerror", None)
        return text + (f" (Windows error {code})" if code else "")
    return str(e)


def _err(msg: str) -> WinIOError:
    code = ctypes.get_last_error()
    return WinIOError(code, f"{msg} (Windows error {code}: {ctypes.FormatError(code).strip()})")


# ---------------------------------------------------------------- buffers
class AlignedBuffer:
    """Page-aligned memory, as unbuffered I/O requires."""

    def __init__(self, size: int):
        self.size = size
        self.addr = k32.VirtualAlloc(None, size, 0x3000, 0x04)
        if not self.addr:
            raise _err("Could not allocate I/O buffer")
        self.view = memoryview((ctypes.c_char * size).from_address(self.addr)).cast("B")

    def free(self):
        if self.addr:
            self.view.release()
            k32.VirtualFree(self.addr, 0, 0x8000)
            self.addr = None


# ---------------------------------------------------------------- handles
class Handle:
    def __init__(self, path: str, write: bool, create: bool = False, share: int = 0):
        access = GENERIC_READ | (GENERIC_WRITE if write else 0)
        disp = CREATE_ALWAYS if create else OPEN_EXISTING
        flags = FILE_FLAG_NO_BUFFERING | FILE_FLAG_WRITE_THROUGH
        h = k32.CreateFileW(path, access, share, None, disp, flags, None)
        if h is None or h == INVALID_HANDLE:
            raise _err(f"Could not open {path}")
        self.h = h
        self.path = path

    def write(self, buf: AlignedBuffer, n: int) -> None:
        done = wt.DWORD()
        if not k32.WriteFile(self.h, buf.addr, n, ctypes.byref(done), None) or done.value != n:
            raise _err("Write failed")

    def read(self, buf: AlignedBuffer, n: int) -> None:
        done = wt.DWORD()
        if not k32.ReadFile(self.h, buf.addr, n, ctypes.byref(done), None) or done.value != n:
            raise _err("Read failed")

    def seek(self, offset: int) -> None:
        if not k32.SetFilePointerEx(self.h, offset, None, 0):
            raise _err("Seek failed")

    def ioctl(self, code: int, out_size: int = 0, inp: bytes | None = None) -> bytes:
        out = ctypes.create_string_buffer(out_size) if out_size else None
        ret = wt.DWORD()
        in_buf = ctypes.create_string_buffer(inp, len(inp)) if inp else None
        ok = k32.DeviceIoControl(self.h, code, in_buf, len(inp) if inp else 0,
                                 out, out_size, ctypes.byref(ret), None)
        if not ok:
            raise _err(f"Device control 0x{code:X} failed")
        return out.raw[:ret.value] if out else b""

    def close(self):
        if self.h:
            k32.CloseHandle(self.h)
            self.h = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def _query_handle(path: str):
    """Open a device with no data access; enough for informational IOCTLs."""
    h = k32.CreateFileW(path, 0, FILE_SHARE_READ | FILE_SHARE_WRITE, None, OPEN_EXISTING, 0, None)
    if h is None or h == INVALID_HANDLE:
        return None
    obj = Handle.__new__(Handle)
    obj.h, obj.path = h, path
    return obj


def no_compression(h: Handle, path: str) -> None:
    """Make sure Windows doesn't compress a new test file, as it does in a compressed folder (NTFS). It would
    ignore FILE_FLAG_NO_BUFFERING, so the data could be read back from the PC's memory instead of the drive."""
    attrs = k32.GetFileAttributesW(ctypes.c_wchar_p(path))
    if attrs != -1 and attrs & 0x800:                  # FILE_ATTRIBUTE_COMPRESSED
        try:
            h.ioctl(FSCTL_SET_COMPRESSION, 0, struct.pack("<H", 0))
        except WinIOError as e:
            raise RuntimeError("The drive compresses its files and this could not be turned off, so the test would "
                               "not be reliable. Turn off compression in the drive's Properties and try again.") from e


def file_place(path: str, offset: int = 0) -> int | None:
    """Where on its volume a byte of a file is stored, in bytes from the start of the file area. None if unknown."""
    spc, bps, free, total = (wt.DWORD() for _ in range(4))
    root = os.path.splitdrive(os.path.abspath(path))[0] + "\\"
    if not k32.GetDiskFreeSpaceW(ctypes.c_wchar_p(root), ctypes.byref(spc), ctypes.byref(bps), ctypes.byref(free),
                                 ctypes.byref(total)):
        return None
    h = _query_handle(path)
    if h is None:
        return None
    try:
        raw = h.ioctl(FSCTL_GET_RETRIEVAL_POINTERS, 65536, struct.pack("<q", 0))
    except WinIOError:
        return None
    finally:
        h.close()
    cluster = spc.value * bps.value
    if len(raw) < 32 or not cluster:
        return None
    count, _, vcn = struct.unpack_from("<IIq", raw)
    for i in range(min(count, (len(raw) - 16) // 16)):      # each piece: where the next one begins, where this one is
        next_vcn, lcn = struct.unpack_from("<qq", raw, 16 + i * 16)
        if vcn * cluster <= offset < next_vcn * cluster:
            return lcn * cluster + offset - vcn * cluster if lcn >= 0 else None
        vcn = next_vcn
    return None


# ---------------------------------------------------------------- drives
@dataclass
class DriveInfo:
    letter: str                 # "E"
    label: str = ""
    filesystem: str = ""
    total: int = 0              # volume size (bytes)
    free: int = 0
    disk_number: int | None = None
    disk_size: int | None = None        # whole device as reported to Windows
    partition_offset: int | None = None
    partition_length: int | None = None  # the part of the device this drive letter covers
    write_protected: bool = False
    vendor: str = ""
    product: str = ""
    serial: str = ""
    bus: str = ""
    volume_serial: int = 0              # the file system's serial number (changes when reformatted)
    entries: list[str] = field(default_factory=list)   # top-level files/folders
    listed: bool = True                 # False: the files could not be listed, so there may be some

    @property
    def has_files(self) -> bool:
        return bool(self.entries) or not self.listed

    def same_card(self, other: "DriveInfo | None") -> bool:
        """True if `other` (read again later) is still the card these details describe. Card readers
        often give every card the same device serial, so the file system's own serial and the
        partition layout are compared too."""
        return other is not None and all(getattr(self, k) == getattr(other, k) for k in (
            "letter", "volume_serial", "filesystem", "label", "total", "disk_size", "partition_offset",
            "partition_length", "serial"))

    @property
    def root(self) -> str:
        return f"{self.letter}:\\"

    @property
    def device_name(self) -> str:
        return " ".join(p for p in (self.vendor, self.product) if p).strip() or "Unknown device"

    @property
    def reach(self) -> int | None:
        """Bytes Windows can use through this drive letter. The file system can be smaller than its partition."""
        return min(self.partition_length, self.total or self.partition_length) if self.partition_length else None

    @property
    def coverage(self) -> float | None:
        """Share of the whole device that this drive letter covers (None if unknown)."""
        if self.disk_size and self.partition_length:
            return self.reach / self.disk_size
        return None

    @property
    def partly_covered(self) -> bool:
        """True when other partitions or unallocated space would be left untested."""
        c = self.coverage
        return c is not None and c < 0.9

    def describe(self) -> str:
        lab = self.label or "no label"
        return f"{self.letter}:  {lab}  ·  {fmt_gb(self.total)}  ·  {self.filesystem or '?'}  ·  {self.device_name}"


BUS_TYPES = {1: "SCSI", 2: "ATAPI", 3: "ATA", 4: "IEEE 1394", 5: "SSA", 6: "Fibre", 7: "USB", 8: "RAID",
             9: "iSCSI", 10: "SAS", 11: "SATA", 12: "SD", 13: "MMC", 17: "NVMe", 18: "SCM", 19: "UFS"}


def fmt_gb(n: int | float | None, digits: int = 2) -> str:
    if n is None:
        return "?"
    return f"{n / 1e9:.{digits}f} GB"


def system_drive_letter() -> str:
    return os.environ.get("SystemDrive", "C:")[0].upper()


def is_testable_removable(letter: str) -> bool:
    """A removable drive that isn't the system drive (checked again right before deleting anything)."""
    letter = letter.upper()
    return (letter != system_drive_letter() and letter != _windows_drive_letter()
            and k32.GetDriveTypeW(f"{letter}:\\") == DRIVE_REMOVABLE)


def _windows_drive_letter() -> str:
    buf = ctypes.create_unicode_buffer(261)
    n = k32.GetSystemWindowsDirectoryW(buf, 261)
    return buf.value[0].upper() if n else "C"


def list_removable_drives() -> list[DriveInfo]:
    mask = k32.GetLogicalDrives()
    sysd = system_drive_letter()
    out = []
    for i in range(26):
        if not mask & (1 << i):
            continue
        letter = chr(65 + i)
        if letter in (sysd, _windows_drive_letter()):
            continue
        if k32.GetDriveTypeW(f"{letter}:\\") != DRIVE_REMOVABLE:
            continue
        info = get_drive_info(letter)
        if info is not None:
            out.append(info)
    return out


def get_drive_info(letter: str) -> DriveInfo | None:
    root = f"{letter}:\\"
    label = ctypes.create_unicode_buffer(261)
    fs = ctypes.create_unicode_buffer(261)
    vser = wt.DWORD()
    if not k32.GetVolumeInformationW(root, label, 261, ctypes.byref(vser), None, None, fs, 261):
        return None   # no media inserted / unreadable
    total, free = ctypes.c_ulonglong(), ctypes.c_ulonglong()
    k32.GetDiskFreeSpaceExW(root, None, ctypes.byref(total), ctypes.byref(free))
    info = DriveInfo(letter=letter, label=clean_text(label.value), filesystem=clean_text(fs.value),
                     total=total.value, free=free.value, volume_serial=vser.value)
    try:
        info.entries = sorted(clean_text(e) for e in os.listdir(root) if e.lower() != "system volume information")
    except OSError:
        info.listed = False

    vol = _query_handle(f"\\\\.\\{letter}:")
    if vol:
        info.vendor, info.product, info.serial, info.bus = device_ids(vol)
        try:
            raw = vol.ioctl(IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS, 64)
            n, = struct.unpack_from("<I", raw)
            if n >= 1:
                disk, start, length = struct.unpack_from("<I4xqq", raw, 8)
                info.disk_number, info.partition_offset, info.partition_length = disk, start, length
        except (WinIOError, struct.error):
            pass
        try:
            vol.ioctl(IOCTL_DISK_IS_WRITABLE)
        except WinIOError as e:
            info.write_protected = e.errno == ERROR_WRITE_PROTECT
        vol.close()

    if info.disk_number is not None:
        disk = _query_handle(f"\\\\.\\PhysicalDrive{info.disk_number}")
        if disk:
            try:
                raw = disk.ioctl(IOCTL_DISK_GET_DRIVE_GEOMETRY_EX, 256)
                info.disk_size, = struct.unpack_from("<q", raw, 24)
            except (WinIOError, struct.error):
                pass
            disk.close()
    return info


def device_ids(h: Handle) -> tuple[str, str, str, str]:
    """(vendor, product, serial, bus) of the device behind an open volume or disk handle; blanks if unknown."""
    try:
        raw = h.ioctl(IOCTL_STORAGE_QUERY_PROPERTY, 1024, struct.pack("<II4x", 0, 0))
        _, _, _, _, _, _, ven, prod, _, ser, bus, _ = struct.unpack_from("<IIBBBBIIIIII", raw)
    except (WinIOError, struct.error):
        return "", "", "", ""

    def s(off):
        if not off or off >= len(raw):
            return ""
        end = raw.find(b"\0", off)
        return clean_text(raw[off:end if end >= 0 else len(raw)].decode("ascii", "replace")).strip()
    return s(ven).rstrip("-"), s(prod), s(ser), BUS_TYPES.get(bus, "")


def removable_writes_denied() -> bool:
    """True if Windows is set (by Group Policy or the registry) not to allow writing to removable drives."""
    import winreg
    checks = [(r"SOFTWARE\Policies\Microsoft\Windows\RemovableStorageDevices", "Deny_All"),
              (r"SOFTWARE\Policies\Microsoft\Windows\RemovableStorageDevices"
               r"\{53f5630d-b6bf-11d0-94f2-00a0c91efb8b}", "Deny_Write")]
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        for key, value in checks:
            try:
                with winreg.OpenKey(hive, key) as k:
                    if winreg.QueryValueEx(k, value)[0] == 1:
                        return True
            except OSError:
                pass
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\StorageDevicePolicies") as k:
            return winreg.QueryValueEx(k, "WriteProtect")[0] == 1
    except OSError:
        return False


def device_present(letter: str) -> bool:
    """Is a readable volume still mounted at this drive letter?"""
    root = f"{letter}:\\"
    if k32.GetDriveTypeW(root) <= 1:        # DRIVE_UNKNOWN / DRIVE_NO_ROOT_DIR
        return False
    fs = ctypes.create_unicode_buffer(64)
    return bool(k32.GetVolumeInformationW(root, None, 0, None, None, None, fs, 64))


def app_drive_letters() -> set[str]:
    """Drives the app itself depends on: where it runs from, unpacks to, and saves to."""
    paths = [sys.executable, os.path.abspath(sys.argv[0]) if sys.argv and sys.argv[0] else "",
             getattr(sys, "_MEIPASS", ""), os.environ.get("TEMP", ""), documents_folder(),
             os.environ.get("LOCALAPPDATA", "")]
    out = set()
    for p in paths:
        drive = os.path.splitdrive(p)[0]
        if len(drive) == 2 and drive[1] == ":":
            out.add(drive[0].upper())
    return out


# ---------------------------------------------------------------- misc shell helpers
def is_admin() -> bool:
    try:
        return bool(shell32.IsUserAnAdmin())
    except Exception:
        return False


def known_folder(csidl: int) -> str | None:
    """A system folder as Windows reports it (CSIDL), or None."""
    buf = ctypes.create_unicode_buffer(260)
    shell32.SHGetFolderPathW.argtypes = [wt.HWND, ctypes.c_int, wt.HANDLE, wt.DWORD, wt.LPWSTR]
    if shell32.SHGetFolderPathW(None, csidl, None, 0, buf) == 0 and buf.value:
        return buf.value
    return None


def documents_folder() -> str:
    buf = ctypes.create_unicode_buffer(260)
    shell32.SHGetFolderPathW.argtypes = [wt.HWND, ctypes.c_int, wt.HANDLE, wt.DWORD, wt.LPWSTR]
    if shell32.SHGetFolderPathW(None, 5, None, 0, buf) == 0 and buf.value:
        return buf.value
    return os.path.join(os.path.expanduser("~"), "Documents")


def app_data_folder() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    path = os.path.join(base, "FlashMemoryTester")
    os.makedirs(path, exist_ok=True)
    return path
