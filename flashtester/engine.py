"""Test engine. Two modes:

* FullTest  - fills all free space with files of stamped data, then reads every
              byte back. Exact, slow, and doesn't change existing files itself (some
              fakes overwrite them, see S4 in docs/SPEC.md). Samples what it has
              written along the way, and stops filling once much of it is gone.
* QuickTest - as the signed-in user, locks the volume and tests ~256 spots
              spread over the whole card, saving and restoring the original data
              at each spot, plus a wrap-around probe. Fast, approximate.

Every 4 KiB sector of test data starts with MAGIC + run id + its own absolute
position. When a sector reads back wrong, its stamp tells us whether the data was
never stored (no valid stamp) or belongs somewhere else (wrap-around). For
wrap-around the distance between the two positions is a multiple of the card's
real capacity, which is how that capacity is measured.

Events are delivered through a callback so the GUI can run the test in a thread.
"""
from __future__ import annotations

import bisect
import ctypes
import hashlib
import json
import os
import random
import re
import shutil
import stat
import struct
import threading
import time
from collections import Counter
from dataclasses import dataclass, field, asdict
from datetime import datetime
from typing import Callable

from . import __version__, winio
from .winio import AlignedBuffer, Handle, WinIOError

SECT = 4096
MAGIC = b"FLASHTST"
STAMP = struct.Struct("<8sQQ")
TEST_DIR = "FlashTester-testdata"
FULL_CHUNK = 4 * 1024 * 1024
FILE_SIZE = 1024 * 1024 * 1024
PROBE_SIZE = 2 * FULL_CHUNK
MAP_CELLS = 128
# Full test: checks while the drive is being filled (see FullTest._check_so_far)
CHECK_FIRST = 1024 * 1024 * 1024       # first check after this much data...
CHECK_GROWTH = 1.25                    # ...then each time this much more has been written
CHECK_GROWTH_LOSS = 1.1                # closer together once something is missing
CHECK_SPOTS = 128                      # at most this many spots per check...
CHECK_SIZE = 1024 * 1024               # ...of this size
STOP_SHARE = 0.25                      # stop filling when at least this share is gone...
STOP_BYTES = 1024 * 1024 * 1024        # ...and at least this much (a small bad patch must not end the test)
STOP_TAIL = 4 * 1024 * 1024 * 1024     # once that is true, keep writing until this much is written past the first loss
START_SLACK = 64 * 1024 * 1024         # test data this close to the start of the free space counts as at the start

ERROR_ACCESS_DENIED = 5
DISK_FULL_ERRORS = (winio.ERROR_HANDLE_DISK_FULL, winio.ERROR_DISK_FULL)
# Access denied, file in use, part of a file locked: other software or a setting, never a fault of the drive.
NOT_THE_DRIVE = (ERROR_ACCESS_DENIED, 32, 33)
BUSY_TRIES, BUSY_WAIT = 15, 2.0        # a test file in use by another program: how often and long (s) to wait
RETRY_WAIT = 1.0                       # pause (s) before a failed write is tried again
REREAD_MAX = 64                        # wrong or failed reads are tried again until this many have proved real
SHAKY = 4                              # this many places that needed a second read: no clear result

Event = Callable[..., None]


class Cancelled(Exception):
    pass


class DeviceDisconnected(RuntimeError):
    def __init__(self):
        super().__init__("The drive was disconnected during the test, or the card reader stopped responding.")


class WriteProtected(RuntimeError):
    def __init__(self):
        super().__init__("The drive is write-protected. If it is a full-size SD card, slide the small lock switch on its "
                         "side towards the metal contacts, then insert it again.")


class WritesDeniedByPolicy(RuntimeError):
    error_kind = "policy"

    def __init__(self):
        super().__init__("Windows is set up not to allow writing to removable drives (a policy often used on work "
                         "or school computers), so neither test can run. Nothing on the drive was changed. Ask "
                         "whoever manages this computer, or test the drive on another one.")


class FullTestBlocked(RuntimeError):
    error_kind = "blocked_full"

    def __init__(self):
        super().__init__("Windows did not let the app use its test files on the drive. This is usually security "
                         "software (antivirus or ransomware protection) or a setting on this computer, so it isn't "
                         "counted against the drive.")


class TestFilesInUse(RuntimeError):
    error_kind = "files_in_use"

    def __init__(self):
        super().__init__("Another program kept one of the test files open, so the test could not finish. This isn't "
                         "counted against the drive.")


class SpaceTaken(RuntimeError):
    error_kind = "space_taken"

    def __init__(self, written: int, planned: int):
        super().__init__(f"The drive ran out of space after {winio.fmt_gb(written)}, although {winio.fmt_gb(planned)} "
                         "was free when the test began. Something else may have saved files to the drive, or its record "
                         "of free space is wrong. The rest was not tested.")


class Shaky(RuntimeError):
    def __init__(self, n: int):
        super().__init__(f"{n} times, writing or reading went wrong once and worked correctly when tried again, so the test "
                         "has no clear result. The connection or the drive may be unreliable: try another USB port or "
                         "card reader and run the test again.")


REREAD_NOTE = ("{} time(s), writing or reading went wrong once and worked correctly when tried again. A loose connection can "
               "cause that. If "
               "it happens again with another USB port or card reader, the drive may be failing.")


def _error_text(e: BaseException) -> str:
    """Plain text for an error, never empty: an empty message must not look like a clean finish."""
    return winio.describe(e) or f"The test stopped because of an unexpected error ({type(e).__name__})."


def _access_denied(e: BaseException) -> bool:
    if getattr(e, "error_kind", "") == "blocked":
        return True
    if isinstance(e, WinIOError):
        return e.errno == 5                       # its errno is the Windows error code
    return isinstance(e, OSError) and getattr(e, "winerror", None) == 5


# ------------------------------------------------------------------ result
@dataclass
class TestResult:
    mode: str                                  # "full" | "quick"
    drive: dict
    app_version: str = __version__             # the version that ran the test: the method has changed between versions
    started: str = ""
    finished: str = ""
    completed: bool = False
    cancelled: bool = False
    disconnected: bool = False
    fatal_error: str | None = None
    error_kind: str = ""                       # the error_kind of the exception that ended the test, or ""
    planned_bytes: int = 0                     # bytes the test set out to cover (the map's full width)
    existing_bytes: int = 0                    # full mode: space already used by files when the test began
    writes_ignored: bool = False               # the card returned unchanged content after being written
    at_start: bool = True                      # full mode: Windows put the test data at the start of the free space
    rereads: int = 0                           # times that writing or reading went wrong, but not when tried again
    unchanged_sectors: int = 0                 # failed sectors that still held their pre-test content
    checks: int = 0                            # full mode: checks done while the drive was being filled
    check_written: int = 0                     # last such check: bytes written by then, spots read, spots lost
    check_spots: int = 0
    check_lost: int = 0
    check_history: list = field(default_factory=list)   # every check: [bytes written, spots read, spots lost]
    stopped_early: bool = False                # much of the data was gone, so the rest wasn't filled
    displaced: bool = False                    # data that had read back correctly vanished, oldest first
    tested_bytes: int = 0                      # bytes actually read back and checked
    good_bytes: int = 0
    bad_bytes: int = 0
    first_bad_offset: int | None = None
    first_bad_place: int | None = None         # full mode: where on the drive that is, if Windows can tell
    last_good_before_bad: int | None = None    # quick mode: end of last good spot below first bad
    aliased_sectors: int = 0
    garbage_sectors: int = 0
    alias_distances: list = field(default_factory=list)   # [[distance, count], ...] most common first
    alias_period: int | None = None            # real capacity measured from wrap-around, if any
    write_errors: int = 0
    read_errors: int = 0
    write_speed: float = 0.0                   # bytes/s
    read_speed: float = 0.0
    read_speed_good: float = 0.0
    write_seconds: float = 0.0
    read_seconds: float = 0.0
    samples: int = 0
    sample_size: int = 0
    checked_samples: int = 0
    bad_samples: int = 0
    unreadable_samples: int = 0
    unsteady_samples: int = 0                  # quick mode: spots that read differently each time, so never written
    error_samples: int = 0                     # quick mode: spots with a write error, a read error or both
    writes_refused: bool = False               # quick mode: every write that was tried gave an error
    restore_problems: int = 0
    backup_kept: bool = False                  # quick test: original data still saved on this PC
    cells: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def alias_period(distances: Counter) -> int | None:
    """Smallest wrap-around distance seen often enough to be trusted."""
    total = sum(distances.values())
    if not total:
        return None
    floor = max(4, total * 0.01)
    good = [d for d, c in distances.items() if d > 0 and c >= floor]
    return min(good) if good else None


# ------------------------------------------------------------------ pattern
class Pattern:
    def __init__(self, run_id: int, size: int):
        self.run_id = run_id
        self.size = size
        self.rnd = random.Random(run_id).randbytes(size + 65536)
        self.aliases: Counter = Counter()

    def fill(self, buf: AlignedBuffer, abs_pos: int, n: int) -> None:
        r = (abs_pos // SECT * 7919) % 65536
        buf.view[:n] = self.rnd[r:r + n]
        for s in range(0, n, SECT):
            STAMP.pack_into(buf.view, s, MAGIC, self.run_id, abs_pos + s)

    def block(self, write_pos: int, offset: int) -> bytes:
        """The exact 4 KB block that fill(buf, write_pos, ...) put at write_pos + offset."""
        r = (write_pos // SECT * 7919) % 65536
        b = bytearray(self.rnd[r + offset:r + offset + SECT])
        STAMP.pack_into(b, 0, MAGIC, self.run_id, write_pos + offset)
        return bytes(b)

    def stamp_of(self, data, offset: int = 0) -> int | None:
        """Position stamped into a sector by this run, or None if it isn't our data."""
        magic, rid, stamp = STAMP.unpack_from(data, offset)
        return stamp if magic == MAGIC and rid == self.run_id else None

    def compare(self, got: bytes, expected: bytes, abs_pos: int, res: TestResult) -> int:
        """Count bad sectors in one buffer; classify them as aliased or garbage."""
        if got == expected:
            return 0
        bad = 0
        for s in range(0, len(got), SECT):
            if got[s:s + SECT] == expected[s:s + SECT]:
                continue
            bad += 1
            here = abs_pos + s
            stamp = self.stamp_of(got, s)
            if stamp is not None and stamp != here:
                res.aliased_sectors += 1
                self.aliases[stamp - here] += 1
            else:
                res.garbage_sectors += 1
            if res.first_bad_offset is None or here < res.first_bad_offset:
                res.first_bad_offset = here
        return bad


# ------------------------------------------------------------------ base
class _Base:
    mode = ""

    def __init__(self, drive: winio.DriveInfo, on_event: Event, cancel: threading.Event):
        self.drive = drive
        self.emit = on_event
        self.cancel = cancel
        self.run_id = random.getrandbits(63)
        self.res = TestResult(mode=self.mode, drive=asdict(drive))

    def check_cancel(self):
        if self.cancel.is_set():
            raise Cancelled()

    def phase(self, name: str, total: int):
        self.emit("phase", name=name, total=total)

    def progress(self, done: int, total: int, t0: float):
        dt = max(time.time() - t0, 1e-6)
        self.emit("progress", done=done, total=total, speed=done / dt)

    def device_alive(self) -> bool:
        return winio.device_present(self.drive.letter)

    def io_error(self, e: OSError) -> None:
        """Turn errors that are about the device (unplugged, write-protected) into the
        matching exception. Returns normally if the error is about the data, so the
        caller can count it as a bad area of the card."""
        code = getattr(e, "winerror", None) or e.errno
        if code == winio.ERROR_WRITE_PROTECT:
            raise WriteProtected() from e
        if code in winio.DISCONNECT_ERRORS or not self.device_alive():
            raise DeviceDisconnected() from e

    def _write_error(self, e: OSError, last: bool) -> None:
        """io_error() for a write that is tried again. "Write-protected" can be a glitch too, such as a loose lock switch."""
        try:
            self.io_error(e)
        except WriteProtected:
            if last:
                raise

    def run(self) -> TestResult:
        self.res.started = datetime.now().isoformat(timespec="seconds")
        try:
            self._run()
            self.res.completed = not self.res.cancelled
        except Cancelled:
            self.res.cancelled = True
        except DeviceDisconnected as e:
            self.res.disconnected = True
            self.res.fatal_error = _error_text(e)
        except Exception as e:  # noqa: BLE001 - surfaced to the user
            if _access_denied(e) and not isinstance(e, WritesBlockedMidway) and winio.removable_writes_denied():
                e = WritesDeniedByPolicy()
            self.res.fatal_error = _error_text(e)
            self.res.error_kind = getattr(e, "error_kind", "")
        finally:
            self.res.finished = datetime.now().isoformat(timespec="seconds")
            self.res.good_bytes = max(self.res.tested_bytes - self.res.bad_bytes, 0)
        return self.res

    def _run(self):
        raise NotImplementedError


# ------------------------------------------------------------------ full test
def _is_link(path: str) -> bool:
    """True for symbolic links, junctions and other reparse points: never follow them, since one on
    the card could point anywhere on the PC."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False                           # any other error is raised: it could be a link
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400)


def _remove_link(path: str) -> None:
    """Remove a link itself, never what it points to."""
    try:
        os.rmdir(path)           # directory link or junction
    except OSError:
        os.unlink(path)


class UnsafeName(RuntimeError):
    def __init__(self):
        super().__init__("The drive holds a file or folder with a name that Windows doesn't allow. Such a name can be "
                         "a fault, or a trick to make programs delete files on the PC, so the app stopped deleting. "
                         "If you want to empty the drive, format it in Windows instead (this erases everything on it).")


def _child(folder: str, name: str) -> str:
    """The path of something in a folder on the card. Names come from the card, so they are untrusted: one such as
    "C:Documents" or "..\\x" would make os.path.join, or Windows, point somewhere else entirely."""
    if not name.rstrip(" .") or any(c in name for c in "\\/:\0"):
        raise UnsafeName()
    return os.path.join(folder, name)


def _remove_any(path: str, guard: Callable[[], None] | None = None) -> None:
    """Delete a file, folder tree or link on the card without following links or leaving the folder. (Not
    shutil.rmtree: it joins names from the card without checking them.) guard is called before each step, and
    raises to stop."""
    todo = [(path, False)]
    while todo:
        if guard:
            guard()
        p, emptied = todo.pop()
        try:
            if emptied:
                _force_remove(os.rmdir, p)
            elif _is_link(p):
                _remove_link(p)
            elif os.path.isdir(p):
                todo.append((p, True))
                todo += [(_child(p, name), False) for name in os.listdir(p)]
            elif os.path.lexists(p):
                _force_remove(os.remove, p)
        except FileNotFoundError:
            pass


def _check_names(top: str, guard: Callable[[], None] | None = None) -> None:
    """Refuse a card with unsafe names before anything on it is deleted. (They are checked again when deleting.)"""
    todo = [top]
    while todo:
        folder = todo.pop()
        try:
            names = os.listdir(folder)
        except OSError:
            continue
        for name in names:
            if guard:
                guard()
            p = _child(folder, name)
            try:
                if not _is_link(p) and os.path.isdir(p):
                    todo.append(p)
            except OSError:
                pass                           # raised again when it is to be deleted


def wipe_drive(drive: winio.DriveInfo, log: Event | None = None, guard: Callable[[], None] | None = None) -> None:
    """Delete everything at the root of the card except System Volume Information. guard: see _remove_any."""
    root = drive.root
    _check_names(root, guard)
    for name in os.listdir(root):
        if name.lower() == "system volume information":
            continue
        try:
            _remove_any(_child(root, name), guard)
        except OSError as e:
            # Without the file's name: it belongs to the card's owner and would end up in the report.
            reason = (e.strerror or "unknown error").rstrip(".")
            raise OSError(e.errno, f"A file or folder on the drive could not be deleted ({reason})") from e
    if log:
        log("log", text="Deleted existing files on the drive.")


def _force_remove(func, path):
    """Delete a file or empty folder, also if it is marked read-only."""
    if not _is_link(path):
        try:
            os.chmod(path, stat.S_IWRITE | stat.S_IREAD)     # no follow_symlinks: not supported on Windows before Python 3.13; links are excluded above
        except OSError:
            pass
    func(path)


class FullTest(_Base):
    mode = "full"

    def __init__(self, drive, on_event, cancel, wipe_first: bool = False):
        super().__init__(drive, on_event, cancel)
        self.wipe_first = wipe_first
        self.dir = os.path.join(drive.root, TEST_DIR)
        self._looked = 0.0

    def device_alive(self) -> bool:
        # Another card at the same letter means this one has gone.
        if not super().device_alive():
            return False
        now = winio.get_drive_info(self.drive.letter)
        return now is not None and now.volume_serial == self.drive.volume_serial

    def _guard(self, always: bool = False):
        """While deleting: stop if the user cancelled, or if this is no longer the confirmed drive."""
        self.check_cancel()
        if not always and time.monotonic() - self._looked < 0.3:
            return
        now = winio.get_drive_info(self.drive.letter)
        if now is None:
            raise DeviceDisconnected()
        if not self.drive.same_card(now):
            raise RuntimeError(f"Another drive is now in {self.drive.letter}:, so the test was stopped. Insert the drive "
                               "you want to test and start again.")
        self._looked = time.monotonic()

    def _run(self):
        res = self.res
        self._own_dir = False
        self._stopped: RuntimeError | None = None      # why filling ended early, if it wasn't the drive
        self._lost_spots: set[int] = set()
        self._first_lost, self._silent_loss, self._loss_seen = 0, False, False
        try:
            try:
                # The card may have been swapped, or the letter reused, since the user confirmed.
                now = winio.get_drive_info(self.drive.letter)
                if now is None:
                    raise DeviceDisconnected()
                if not self.drive.same_card(now) or not winio.is_testable_removable(self.drive.letter) \
                        or self.drive.letter in winio.app_drive_letters():
                    raise RuntimeError(f"Drive {self.drive.letter}: is no longer the drive you confirmed, so "
                                       "nothing was deleted or changed. Check the drive and start the test again.")
                if self.wipe_first:
                    self.phase("Deleting existing files", 0)
                    try:
                        wipe_drive(self.drive, self.emit, self._guard)
                    except Cancelled:
                        res.notes.append("The test was stopped while files were being deleted. Those deleted before that "
                                         "are gone; the rest are still on the drive.")
                        raise
                self._reset_allocation()
                self._guard(always=True)
                self._own_dir = True             # from here on, the test folder is this run's to tidy up
                _remove_any(self.dir)
                os.mkdir(self.dir)               # fails if anything appeared there meanwhile
                self._check_test_dir()
            except OSError as e:
                self.io_error(e)
                if _access_denied(e):
                    raise self._blocked() from e
                raise

            fresh = winio.get_drive_info(self.drive.letter)
            if fresh is None:
                raise DeviceDisconnected()
            if not self.drive.same_card(fresh):
                self._guard(always=True)         # raises, unless it was only misread
            if fresh.write_protected:
                raise WriteProtected()
            res.drive = asdict(fresh)
            res.existing_bytes = max(fresh.total - fresh.free, 0)
            headroom = 64 * 2**20 if fresh.free > 2**30 else 4 * 2**20
            total = fresh.free - headroom
            total -= total % FULL_CHUNK
            if total <= 0:
                raise RuntimeError("The drive has no free space to test. Delete its files, or tick "
                                   "'Delete all files on the drive first'.")
            res.planned_bytes = total
            res.cells = ["untested"] * MAP_CELLS
            self.cell_size = total / MAP_CELLS
            self.emit("cells", cells=list(res.cells))

            if self._writes_ignored():
                return
            files = self._write(total)
            self._verify(files)
            if self._stopped:
                # Something other than the drive ended the filling. What was found wrong still counts, but
                # finding nothing wrong in part of the space isn't a pass.
                if not res.bad_bytes:
                    raise self._stopped
                res.notes.append(str(self._stopped))
            if res.rereads:
                if res.rereads >= SHAKY and not res.bad_bytes and not res.write_errors:
                    raise Shaky(res.rereads)
                res.notes.append(REREAD_NOTE.format(res.rereads))
            if (res.stopped_early or self._loss_seen) and not res.bad_bytes:
                raise RuntimeError("Data that could not be read while the drive was being filled was fine when it was "
                                   "read again, so the test has no clear result. The connection may be unreliable: "
                                   "try another USB port or card reader and run the test again.")
        finally:
            for attempt in range(3 if self._own_dir else 0):
                if attempt == 0:
                    self.emit("phase", name="Removing test files", total=0)
                # Every try, not only the first: the card can be swapped during the pause between tries.
                now = winio.get_drive_info(self.drive.letter)
                if now is None:
                    res.notes.append(f"The drive may still have a folder named {TEST_DIR}, which takes up space. You "
                                     "can delete it.")
                    break
                if not self.drive.same_card(now):
                    res.notes.append(f"Another drive is now in {self.drive.letter}:, so nothing on it was changed. "
                                     f"The tested drive may still have a folder named {TEST_DIR}. You can delete it.")
                    break
                try:
                    _remove_any(self.dir)
                    break
                except (OSError, UnsafeName) as e:
                    if not self.device_alive() or attempt == 2:
                        res.notes.append(f"The test folder {TEST_DIR} could not be removed from the drive "
                                         f"({winio.describe(e)}). You can delete it yourself.")
                        break
                    time.sleep(1)

    def _blocked(self) -> RuntimeError:
        return WritesDeniedByPolicy() if winio.removable_writes_denied() else FullTestBlocked()

    def _open_to_read(self, path: str):
        """Open a test file. A virus scanner or backup program may have it open for a moment, so wait for that."""
        busy = failed = 0
        while True:
            try:
                h = Handle(path, write=False, share=winio.FILE_SHARE_READ)
                self.res.rereads += failed > 0
                return h
            except WinIOError as e:
                self.io_error(e)
                if e.errno in NOT_THE_DRIVE:
                    busy += 1
                    if busy == BUSY_TRIES:
                        raise (self._blocked() if e.errno == ERROR_ACCESS_DENIED else TestFilesInUse()) from e
                else:
                    failed += 1
                    if failed == 3:
                        raise
                wait = BUSY_WAIT if e.errno in NOT_THE_DRIVE else RETRY_WAIT
            if self.cancel.wait(wait):
                raise Cancelled()

    def _create(self, path: str):
        """Create a test file. Like a write error, an error must show three times."""
        for attempt in range(3):
            try:
                h = Handle(path, write=True, create=True)
                self.res.rereads += attempt > 0
                return h
            except WinIOError as e:
                self._write_error(e, attempt == 2)
                if attempt == 2 or e.errno in DISK_FULL_ERRORS or e.errno in NOT_THE_DRIVE:
                    raise
            if self.cancel.wait(RETRY_WAIT):
                raise Cancelled()

    def _read_at(self, h, buf, pos: int):
        """Read one piece of a test file, waiting if another program has locked it."""
        for attempt in range(BUSY_TRIES):
            try:
                h.seek(pos)
                return h.read(buf, FULL_CHUNK)
            except WinIOError as e:
                self.io_error(e)                 # raises if the card has gone away
                if e.errno not in NOT_THE_DRIVE:
                    raise
                if attempt == BUSY_TRIES - 1:
                    raise (self._blocked() if e.errno == ERROR_ACCESS_DENIED else TestFilesInUse()) from e
            if self.cancel.wait(BUSY_WAIT):
                raise Cancelled()

    def _reset_allocation(self):
        """Windows remembers where it last wrote to a drive and carries on from there, even after those files
        are deleted. After an earlier test that can be past a fake's real memory, where nothing is kept. Taking
        the drive offline for a moment makes Windows start from the beginning again. If another program is using
        the drive this isn't possible; _at_start() then notices where the data went."""
        try:
            _LockedVolume(self.drive.letter, write=False).close()
        except (WinIOError, RuntimeError):
            pass                                 # a drive that has gone is noticed by the next step

    def _at_start(self, path: str) -> bool:
        """Did this first test file go to the start of the free space? The first free place can't be further in
        than the space used by existing files."""
        start = winio.file_place(path)
        return start is not None and start <= self.res.existing_bytes + START_SLACK

    def _check_test_dir(self):
        """The test folder must be a real folder on the card, not a link to somewhere else."""
        real = os.path.normcase(os.path.realpath(self.dir))
        root = os.path.normcase(os.path.realpath(self.drive.root))
        if _is_link(self.dir) or not os.path.isdir(self.dir) or os.path.dirname(real) != root.rstrip("\\/") and \
                os.path.dirname(real) != root:
            raise RuntimeError(f"The test folder on {self.drive.letter}: is a link to somewhere else, so the "
                               "test was stopped before writing anything.")

    def _cell(self, pos: int) -> int:
        return min(int(pos / self.cell_size), MAP_CELLS - 1)

    def _writes_ignored(self) -> bool:
        """Before filling the card, check it saves anything at all. Write a small file, read it
        back; if that fails, write different data over the same file and read again. If both
        reads return identical content that is neither test pattern, the writes had no effect:
        the card has locked itself read-only without telling Windows. In that case the result
        is recorded and True is returned, so the slow fill can be skipped."""
        res = self.res
        path = os.path.join(self.dir, "probe.dat")
        buf = AlignedBuffer(FULL_CHUNK)
        self.phase("Checking the drive saves data", 0)
        reads = []
        at_start = False
        try:
            for attempt, rid in enumerate((self.run_id, self.run_id ^ 0x5A5A5A5A5A5A5A5A)):
                pat = Pattern(rid, FULL_CHUNK)
                expected = bytearray()
                got = bytearray()
                try:
                    h = Handle(path, write=True, create=(attempt == 0))   # 2nd pass: same file, no truncation
                    try:
                        for off in range(0, PROBE_SIZE, FULL_CHUNK):
                            pat.fill(buf, off, FULL_CHUNK)
                            expected += buf.view
                            h.write(buf, FULL_CHUNK)
                    finally:
                        h.close()
                    at_start = self._at_start(path)
                    h = Handle(path, write=False)
                    try:
                        for _ in range(0, PROBE_SIZE, FULL_CHUNK):
                            h.read(buf, FULL_CHUNK)
                            got += buf.view
                    finally:
                        h.close()
                except WinIOError as e:
                    self.io_error(e)
                    return False              # errors are measured and reported by the main test
                if got == expected:
                    return False              # the card stores data here: run the normal test
                reads.append((bytes(got), bytes(expected)))
        finally:
            buf.free()
            try:
                os.remove(path)
            except OSError:
                pass
        (first, exp1), (second, exp2) = reads
        if first != second or first == exp1 or second == exp2:
            return False                      # content changed with each write: not read-only
        if not at_start:
            return False                      # could be a fake's missing memory: let the main test find out
        sectors = PROBE_SIZE // SECT
        res.writes_ignored = True
        res.unchanged_sectors = sectors
        res.tested_bytes = res.bad_bytes = PROBE_SIZE
        res.garbage_sectors = sectors
        res.first_bad_offset = 0
        res.cells[0] = "bad"
        self.emit("cell", index=0, status="bad")
        return True

    def _check_so_far(self, files, off: int, pat: Pattern) -> bool:
        """Look at evenly spread spots of everything written so far. A fake holds its data until its real
        memory is full, so this shows the loss soon after that point instead of once the whole claimed size
        has been written. Returns True if filling the rest is pointless: a large share is gone. The caller
        then reads back everything written, so the verdict never rests on these spots alone."""
        res = self.res
        chunks, step = off // FULL_CHUNK, 1
        while chunks > step * CHECK_SPOTS:
            step *= 2                         # doubling keeps later checks on spots seen by earlier ones
        n_sect = CHECK_SIZE // SECT
        good, lost, unreadable = set(), set(), set()
        self.emit("log", text="Checking that the data written so far is still there…")
        buf = AlignedBuffer(CHECK_SIZE)
        exp = None
        try:
            exp = AlignedBuffer(CHECK_SIZE)
            for path, foff, fsize in files:
                first = -(-foff // (step * FULL_CHUNK)) * step * FULL_CHUNK
                spots = range(first, foff + fsize, step * FULL_CHUNK)
                if not spots:
                    continue
                try:
                    h = Handle(path, write=False, share=winio.FILE_SHARE_READ)
                except WinIOError as e:
                    self.io_error(e)
                    try:
                        h = Handle(path, write=False, share=winio.FILE_SHARE_READ)
                    except WinIOError as e2:
                        self.io_error(e2)
                        if e2.errno not in NOT_THE_DRIVE:     # in use: says nothing about the drive
                            unreadable.update(spots)
                        continue
                try:
                    for p in spots:
                        if self.cancel.is_set():
                            return False      # the writing loop stops next
                        pat.fill(exp, p, CHECK_SIZE)
                        want = bytes(exp.view)
                        outcome = None
                        for attempt in range(2):              # a problem must show twice
                            try:
                                h.seek(p - foff)
                                h.read(buf, CHECK_SIZE)
                            except WinIOError as e:
                                self.io_error(e)
                                outcome = unreadable if e.errno not in NOT_THE_DRIVE else None
                                continue
                            got = bytes(buf.view)
                            bad = 0 if got == want else sum(
                                got[s:s + SECT] != want[s:s + SECT] for s in range(0, CHECK_SIZE, SECT))
                            if bad < n_sect / 2:              # a few bad blocks are a fault, not missing memory
                                outcome = good
                                break
                            outcome = lost
                        if outcome is not None:               # None: another program has it, so not known
                            outcome.add(p)
                finally:
                    h.close()
        finally:
            buf.free()
            if exp:
                exp.free()
        n, gone = len(good) + len(lost) + len(unreadable), len(lost) + len(unreadable)
        if not n:
            return False
        res.checks += 1
        res.check_written, res.check_spots, res.check_lost = off, n, gone
        res.check_history.append([off, n, gone])
        stop = gone >= STOP_SHARE * n and gone / n * off >= STOP_BYTES
        if stop:
            res.stopped_early = True
            self._loss_seen = True               # stays set even if filling then goes on to the end
            # Where the loss began, and whether it was silent: _write() keeps writing a while past it (STOP_TAIL),
            # unless the drive just can't be read (that is a fault, not a fake, and more data won't change it).
            self._first_lost = min(lost | unreadable)
            self._silent_loss = len(lost) > len(unreadable)
            # Was it there before, and did the oldest data go first? Then the drive is making room for new
            # data: its memory is full. Failing memory doesn't lose data in the order it was written.
            oldest = sorted(good | lost | unreadable)[:len(lost)]
            res.displaced = bool(good) and len(lost & self._seen_good) >= 4 and not unreadable and \
                sum(p in lost for p in oldest) >= 0.9 * len(lost)
            self._lost_spots = lost               # _verify() must find them lost too
        self._seen_good |= good
        return stop

    def _write_chunk(self, h, buf, pos: int):
        """Write one piece of test data. An error must show three times, so that a glitch doesn't end the test."""
        for attempt in range(3):
            try:
                if attempt:
                    if self.cancel.wait(RETRY_WAIT):
                        raise Cancelled()
                    h.seek(pos)
                h.write(buf, FULL_CHUNK)
                self.res.rereads += attempt > 0
                return
            except WinIOError as e:
                self._write_error(e, attempt == 2)
                if attempt == 2 or e.errno in DISK_FULL_ERRORS or e.errno in NOT_THE_DRIVE:
                    raise

    def _locked_itself(self, pos: int):
        """A drive that took data and then says it is write-protected: failing drives do that to themselves."""
        self.res.write_errors += 1
        self.res.notes.append(f"The drive made itself write-protected after {winio.fmt_gb(pos)}. Drives do that when they "
                              "fail. (On a full-size SD card, also check the small lock switch.)")

    def _write(self, total: int):
        res = self.res
        pat = Pattern(self.run_id, FULL_CHUNK)
        buf = AlignedBuffer(FULL_CHUNK)
        files, off, idx = [], 0, 0
        self._seen_good: set[int] = set()
        next_check = CHECK_FIRST
        may_stop = None                       # only known once the first file is written
        stop_at = None                        # once much is lost: write until this much has been written
        self.phase("Writing test data", total)
        t0 = time.time()
        last_cell = -1
        try:
            stop = False
            while off < total and not stop:
                size = min(FILE_SIZE, total - off)
                path = os.path.join(self.dir, f"{idx:04d}.dat")
                try:
                    h = self._create(path)
                except WriteProtected:
                    if not off:
                        raise
                    self._locked_itself(off)
                    break
                except WinIOError as e:
                    if e.errno in NOT_THE_DRIVE:
                        self._stopped = self._blocked()
                        break
                    if e.errno in DISK_FULL_ERRORS:
                        self._stopped = SpaceTaken(off, total)
                        break
                    res.write_errors += 1
                    res.notes.append(f"A test file could not be created at {winio.fmt_gb(off)}: {winio.describe(e)}")
                    break
                pos = 0
                try:
                    winio.no_compression(h, path)
                    while pos < size:
                        if self.cancel.is_set():
                            stop = True
                            res.cancelled = True
                            break
                        pat.fill(buf, off + pos, FULL_CHUNK)
                        try:
                            self._write_chunk(h, buf, pos)
                        except WriteProtected:
                            if not off + pos:
                                raise
                            self._locked_itself(off + pos)
                            stop = True
                            break
                        except WinIOError as e:
                            if e.errno in DISK_FULL_ERRORS:
                                self._stopped = SpaceTaken(off + pos, total)
                            elif e.errno in NOT_THE_DRIVE:
                                self._stopped = self._blocked()
                            else:
                                res.write_errors += 1
                                res.notes.append(f"Write error at {winio.fmt_gb(off + pos)}: {winio.describe(e)}")
                            stop = True
                            break
                        pos += FULL_CHUNK
                        c = self._cell(off + pos - 1)
                        if c != last_cell:
                            for k in range(last_cell + 1, c + 1):
                                res.cells[k] = "written"
                                self.emit("cell", index=k, status="written")
                            last_cell = c
                        self.progress(off + pos, total, t0)
                finally:
                    h.close()
                if pos:
                    files.append((path, off, pos))
                off += pos
                idx += 1
                if may_stop is None and files:
                    may_stop = res.at_start = self._at_start(files[0][0])
                if stop_at is not None:
                    stop = stop or off >= stop_at          # the drive is known to lose data: just write a little more
                elif not stop and next_check <= off < 0.9 * total:
                    # Checked wherever Windows put the data: a drive that keeps everything loses nothing here, and
                    # one that loses data does so whether or not the data lies at the start of the free space.
                    tc = time.time()
                    stop = self._check_so_far(files, off, pat)
                    t0 += time.time() - tc            # not part of the write speed
                    next_check = off * (CHECK_GROWTH_LOSS if res.check_lost else CHECK_GROWTH)
                    if stop and self._silent_loss and not self.cancel.is_set():
                        # A fake's missing memory shows best from a long run of lost data, and a few surviving
                        # pieces (such as the newest) hide in a short one: write a good deal more past the loss.
                        stop_at = min(self._first_lost + STOP_TAIL, total)
                        if off < stop_at:
                            stop = False
        finally:
            buf.free()
        if res.at_start is False and total > CHECK_FIRST and off < total:
            # (Filled to the end, Windows has used the earlier free space too, so everything was tested.)
            res.notes.append("Windows did not start writing at the beginning of the free space, so the part of the "
                             "drive before the first test file was not tested. If it matters, unplug the drive, plug "
                             "it in again and close other programs using it before the next test.")
        if stop_at is not None and (off >= total or res.cancelled):
            res.stopped_early = False             # all the free space was filled after all, or the user stopped it
        res.write_seconds = time.time() - t0
        res.write_speed = off / res.write_seconds if res.write_seconds else 0
        return files      # cells past the last write stay "untested"

    def _verify(self, files):
        res = self.res
        if not files:
            return
        total = sum(f[2] for f in files)
        pat = Pattern(self.run_id, FULL_CHUNK)
        buf = AlignedBuffer(FULL_CHUNK)
        try:
            exp = AlignedBuffer(FULL_CHUNK)
        except BaseException:
            buf.free()
            raise
        self.phase("Checking test data", total)
        t0 = time.time()
        done = 0
        good_time, good_bytes = 0.0, 0
        cell_bytes = [0.0] * MAP_CELLS       # bytes checked per map cell
        cell_badb = [0.0] * MAP_CELLS        # bad bytes per map cell
        finalized = 0                        # cells below this index have their final colour
        all_sectors = FULL_CHUNK // SECT
        silent: set[int] = set()             # pieces that read back without an error, but wrong
        proved = 0                           # pieces that were wrong twice

        def account(abs_pos: int, bad_sectors: int, final: bool = False):
            nonlocal finalized
            end = abs_pos + FULL_CHUNK
            frac_bad = bad_sectors * SECT / FULL_CHUNK
            for c in range(self._cell(abs_pos), self._cell(end - 1) + 1):
                lo, hi = max(abs_pos, c * self.cell_size), min(end, (c + 1) * self.cell_size)
                if hi > lo:
                    cell_bytes[c] += hi - lo
                    cell_badb[c] += (hi - lo) * frac_bad
            upto = MAP_CELLS if final else min(int(end / self.cell_size), MAP_CELLS)
            while finalized < upto:
                c = finalized
                if cell_bytes[c]:
                    ratio = cell_badb[c] / cell_bytes[c]
                    st = "good" if cell_badb[c] == 0 else ("bad" if ratio >= 0.98 else "partial")
                    res.cells[c] = st
                    self.emit("cell", index=c, status=st)
                finalized += 1

        def unreadable(abs_pos: int):
            res.read_errors += 1
            res.garbage_sectors += all_sectors
            if res.first_bad_offset is None or abs_pos < res.first_bad_offset:
                res.first_bad_offset = abs_pos

        try:
            for path, foff, fsize in files:
                try:
                    h = self._open_to_read(path)
                except WinIOError as e:
                    # A file that can't even be opened usually means the card damaged its own
                    # file system (common with wrap-around fakes). Count the whole file as bad.
                    self.io_error(e)
                    for pos in range(0, fsize, FULL_CHUNK):
                        self.check_cancel()
                        unreadable(foff + pos)
                        res.bad_bytes += FULL_CHUNK
                        done += FULL_CHUNK
                        account(foff + pos, all_sectors, final=(done >= total))
                    res.tested_bytes = done
                    self.progress(done, total, t0)
                    continue
                try:
                    pos = 0
                    while pos < fsize:
                        self.check_cancel()
                        abs_pos = foff + pos
                        tc = time.time()
                        pat.fill(exp, abs_pos, FULL_CHUNK)
                        want, got = bytes(exp.view), None
                        tries = 2 if proved < REREAD_MAX else 1     # one glitch must not condemn a drive
                        for attempt in range(tries):
                            try:
                                self._read_at(h, buf, pos)
                                got = bytes(buf.view)
                            except WinIOError:
                                got = None
                            if got == want:
                                res.rereads += attempt
                                break
                        else:
                            proved += 1
                        if got is None:
                            unreadable(abs_pos)
                            bad = all_sectors
                        else:
                            bad = pat.compare(got, want, abs_pos, res)
                            if bad >= CHECK_SIZE // SECT / 2:
                                silent.add(abs_pos)
                        dt = time.time() - tc
                        if bad == 0:
                            good_time += dt
                            good_bytes += FULL_CHUNK
                        res.bad_bytes += bad * SECT
                        pos += FULL_CHUNK
                        done += FULL_CHUNK
                        res.tested_bytes = done
                        account(abs_pos, bad, final=(done >= total))
                        self.progress(done, total, t0)
                finally:
                    h.close()
        finally:
            buf.free()
            exp.free()
            res.read_seconds = time.time() - t0
            res.read_speed = done / res.read_seconds if res.read_seconds else 0
            res.read_speed_good = good_bytes / good_time if good_time else 0
            res.alias_distances = [[d, c] for d, c in pat.aliases.most_common(10)]
            res.alias_period = alias_period(pat.aliases)
            # "Old data disappeared" must not rest on the samples alone.
            if len(silent & self._lost_spots) < 0.9 * len(self._lost_spots):
                res.displaced = False
            fb = res.first_bad_offset
            for path, foff, fsize in files:
                if fb is not None and foff <= fb < foff + fsize:
                    res.first_bad_place = winio.file_place(path, fb - foff)


# ------------------------------------------------------------------ quick test
# Runs as the signed-in user: Windows lets the user lock a removable volume and read/write it
# directly through its drive letter (\\.\X:). No administrator rights are involved, so nothing
# here crosses a privilege boundary. Security software (such as ransomware protection) may
# still refuse the raw writes; a write check before the test catches that with nothing changed.
QUICK_SAMPLES = 256
MIN_REAL_SIZE = 64 * 2**20             # wrap-around: smallest real capacity looked for
QUICK_SAMPLE_SIZE = 1024 * 1024
BACKUP_PREFIX = "quick-backup-"
BACKUP_VERSION = 2
SECURITY_ADVICE = ("This is usually security software (antivirus or ransomware protection) that stops programs "
                   "writing to disks directly. Use the full test instead: it doesn't need this. If you still want "
                   "the quick test, allow the app in your security software only if you downloaded it from the "
                   "official release page, keep it in a folder only administrators can change (such as Program "
                   "Files), and remove the permission again after testing.")


RESTORE_ADVICE = ("Don't use, delete files from or reformat the drive until the data is back. If security software "
                  "is blocking the app, putting the data back needs the same direct access: allow the app there "
                  "for now (only if you downloaded it from the official release page, and keep it in a folder only "
                  "administrators can change, such as Program Files), try again, then remove the permission.")


class QuickTestBlocked(RuntimeError):
    error_kind = "blocked"

    def __init__(self, detail: str):
        super().__init__("Windows did not let this app write to the drive directly, which the quick test needs. "
                         f"Nothing on the drive was changed. {SECURITY_ADVICE} Details: {detail}")


class WritesBlockedMidway(QuickTestBlocked):
    def __init__(self):
        RuntimeError.__init__(self, "Windows stopped letting the app write to the drive part-way through the "
                                    "test, so it was stopped without a result. This is usually security software "
                                    "(antivirus or ransomware protection) that stops programs writing to disks "
                                    "directly.")


# Room the quick test needs on the PC: the saved card data, its details and the report.
QUICK_PC_SPACE = QUICK_SAMPLES * QUICK_SAMPLE_SIZE + 64 * 2**20


class PCDiskFull(RuntimeError):
    error_kind = "pc_full"

    def __init__(self, folder: str, free: int | None = None):
        drive = os.path.splitdrive(folder)[0] or folder
        have = f" It has {free / 1e6:,.0f} MB free." if free is not None else ""
        super().__init__(f"The quick test needs about {QUICK_PC_SPACE / 1e6:,.0f} MB free on this PC's drive "
                         f"{drive} to keep a copy of the drive's data while it runs.{have} Nothing on the drive was "
                         "changed. Free up some space on that drive, or use the full test, which needs no space "
                         "on the PC.")


def _disk_full(e: BaseException) -> bool:
    return isinstance(e, OSError) and (getattr(e, "winerror", None) in DISK_FULL_ERRORS or e.errno == 28)


class CardInUse(RuntimeError):
    error_kind = "in_use"

    def __init__(self):
        super().__init__("Another program is using the drive, so the quick test can't lock it. Close any "
                         "programs, documents or File Explorer windows using the drive and try again.")


def _backup_paths(run_id: int):
    base = os.path.join(winio.app_data_folder(), f"{BACKUP_PREFIX}{run_id:016x}")
    return base + ".bin", base + ".json"


def _write_json_atomic(path: str, data: dict) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
        f.flush()
        os.fsync(f.fileno())
    # Write-through: the rename is on disk before this returns, and so before the card is written to.
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    if not k32.MoveFileExW(tmp, path, 0x1 | 0x8):           # REPLACE_EXISTING | WRITE_THROUGH
        raise OSError(ctypes.get_last_error(), f"Could not save {path}")


def _valid_meta(meta: dict) -> bool:
    """Structural checks on a backup's details, so a damaged or edited file can't direct writes
    to odd places. The spots must be exactly the ones the quick test uses for a card of that size.
    What is written is decided again from the card itself before restoring."""
    try:
        size, length, pos = meta["sample_size"], meta["length"], meta["positions"]
        skip, left = meta.get("skip", []), meta.get("left", {})
        return (meta.get("version") == BACKUP_VERSION and size == QUICK_SAMPLE_SIZE
                and isinstance(length, int) and length > 0
                and isinstance(meta["letter"], str) and len(meta["letter"]) == 1 and meta["letter"].isalpha()
                and isinstance(meta["bin_sha256"], str) and len(meta["bin_sha256"]) == 64
                and isinstance(pos, list) and len(pos) >= 2 and pos == quick_positions(length, QUICK_SAMPLES, size)
                and isinstance(skip, list) and all(isinstance(i, int) and 0 <= i < len(pos) for i in skip)
                and isinstance(left, dict) and all(isinstance(v, str) and len(v) == 64 for v in left.values()))
    except Exception:  # noqa: BLE001 - any malformed content just makes it invalid
        return False


def pending_backups() -> list[dict]:
    """Backups left behind by an interrupted quick test (power cut, card pulled out), newest first.
    The data file's path is derived from the details file's own name, never read from it."""
    out = []
    folder = winio.app_data_folder()
    names = set(os.listdir(folder))
    for name in names:
        if not (name.startswith(BACKUP_PREFIX) and name.endswith(".json")):
            continue
        stem = name[:-5]
        if not re.fullmatch(BACKUP_PREFIX + "[0-9a-f]{16}", stem):
            continue
        jpath = os.path.join(folder, name)
        try:
            if os.path.getsize(jpath) > 256 * 1024:          # far bigger than any real one
                raise ValueError("too large")
            with open(jpath, encoding="utf-8") as f:
                meta = json.load(f)
            if not isinstance(meta, dict):
                raise ValueError("not an object")
        except OSError:                               # such as in use by a virus scanner: it may be fine
            meta = {"_busy": True}
        except Exception:  # noqa: BLE001 - malformed: offered for deletion only
            meta = {}
        meta["_busy"] = meta.get("_busy") is True and len(meta) == 1
        meta["_json"] = jpath
        meta["_bin"] = os.path.join(folder, stem + ".bin")
        meta["_run_id"] = int(stem[len(BACKUP_PREFIX):], 16)
        try:
            meta["_valid"] = _valid_meta(meta) and os.path.isfile(meta["_bin"]) \
                and os.path.getsize(meta["_bin"]) == len(meta["positions"]) * meta["sample_size"]
        except Exception:  # noqa: BLE001
            meta["_valid"] = False
        out.append(meta)
    # A data file with no details file is a backup that never finished (stopped while saving). The
    # details file is safely on disk before the card is first written to, so the card wasn't changed
    # and these aren't needed.
    for name in names:
        unfinished = (name.endswith(".bin") and name[:-4] + ".json" not in names) or \
            (name.endswith(".json.tmp") and name[:-4] not in names)
        if name.startswith(BACKUP_PREFIX) and unfinished:
            try:
                os.remove(os.path.join(folder, name))
            except OSError:
                pass
    out.sort(key=lambda m: (str(m.get("created", "")), m["_json"]), reverse=True)
    return out


def discard_backup(meta: dict) -> None:
    for p in (meta.get("_bin"), meta.get("_json")):
        try:
            if p:
                os.remove(p)
        except OSError:
            pass


class _LockedVolume:
    """Exclusive, unbuffered access to a removable volume through its drive letter."""

    def __init__(self, letter: str, write: bool = True):
        self.h = Handle(f"\\\\.\\{letter}:", write=write,
                        share=winio.FILE_SHARE_READ | winio.FILE_SHARE_WRITE)
        try:
            try:
                self.h.ioctl(winio.FSCTL_LOCK_VOLUME)
            except WinIOError as e:
                if e.errno in (2, 3, 15, 21, 1167):      # not found / not ready / no device: it has gone
                    raise DeviceDisconnected() from e
                # Never force it: programs with files open on the card could lose unsaved work.
                raise CardInUse() from e
            self.h.ioctl(winio.FSCTL_DISMOUNT_VOLUME)       # safe now: nothing else has it open
            try:
                self.h.ioctl(winio.FSCTL_ALLOW_EXTENDED_DASD_IO)
            except WinIOError:
                pass
            self.length, = struct.unpack("<q", self.h.ioctl(winio.IOCTL_DISK_GET_LENGTH_INFO, 8))
            self.serial = winio.device_ids(self.h)[2]
        except Exception:
            self.h.close()
            raise

    def alive(self) -> bool:
        try:
            self.h.ioctl(winio.IOCTL_DISK_GET_LENGTH_INFO, 8)
            return True
        except WinIOError:
            return False

    def read(self, buf, pos, n):
        self.h.seek(pos)
        self.h.read(buf, n)

    def write(self, buf, pos, n):
        self.h.seek(pos)
        self.h.write(buf, n)

    def close(self):
        try:
            self.h.ioctl(winio.FSCTL_UNLOCK_VOLUME)
        except WinIOError:
            pass
        self.h.close()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _telling(original: bytes) -> bool:
    """Is this content that another drive wouldn't have by chance? Not blank space or an empty file table."""
    return len(set(original)) > 8


def _put_back(vol, buf, chk, pos: int, original: bytes) -> str:
    """Write a spot's original data back and read it again. Returns "ok" (holds its original data),
    "unconfirmed" (the write was accepted but it reads back differently, as on a fake or faulty
    area that can't store data) or, if the write failed and the spot doesn't hold its original data (e.g. a test
    write that only partly landed), "blocked" (access denied, such as by security software), "locked"
    (write-protected) or "refused" (any other error)."""
    n = len(original)
    buf.view[:n] = original
    try:
        vol.write(buf, pos, n)
        failed = ""
    except WinIOError as e:
        failed = {ERROR_ACCESS_DENIED: "blocked", winio.ERROR_WRITE_PROTECT: "locked"}.get(e.errno, "refused")
    try:
        vol.read(chk, pos, n)
        same = bytes(chk.view[:n]) == original
    except WinIOError:
        same = False
    return "ok" if same else (failed or "unconfirmed")


def _settled(vol, chk, pos: int, want: bytes) -> bool:
    """Does a spot hold this, read some time after it was written, so not from the drive's or reader's memory?"""
    for _ in range(2):
        try:
            vol.read(chk, pos, len(want))
            if bytes(chk.view[:len(want)]) == want:
                return True
        except WinIOError:
            pass
    return False


class _SpotJudge:
    """Decides, 4 KB block by 4 KB block, whether a spot on the card holds this test run's data.

    A block counts as the test's only if it is exactly what the test wrote: either the block meant
    for this very place (also when it only partly landed, 512 bytes at a time, as after a power
    cut), or a complete block meant for another spot (a wrap-around fake stores it here). Anything
    else - new files, a different card, noise from a fake's missing memory, or look-alike data
    planted to imitate a test block - is left as it is."""

    PART = 512

    def __init__(self, pat: Pattern, positions: list[int], size: int):
        self.pat, self.pos, self.size = pat, sorted(positions), size

    def _block(self, now: bytes, orig: bytes, spot: int, s: int) -> tuple[bytes, bool, bool]:
        """One block: (what belongs there, some of it is the test's, some of it is something else and is kept)."""
        blk, was = now[s:s + SECT], orig[s:s + SECT]
        if blk == was:
            return was, False, False
        own = self.pat.block(spot, s)
        if blk == own:
            return was, True, False
        st = self.pat.stamp_of(now, s)
        if st is not None:
            k = bisect.bisect_right(self.pos, st) - 1
            if k >= 0 and st < self.pos[k] + self.size and (st - self.pos[k]) % SECT == 0 \
                    and blk == self.pat.block(self.pos[k], st - self.pos[k]):
                return was, True, False                          # aliased from another spot
        # partly landed, or partly written over since: decided for each 512-byte piece
        out, ours, kept = bytearray(was), False, False
        for q in range(0, SECT, self.PART):
            piece = blk[q:q + self.PART]
            if piece == own[q:q + self.PART]:
                ours = True
            elif piece != was[q:q + self.PART]:
                out[q:q + self.PART], kept = piece, True
        return bytes(out), ours, kept

    def state(self, now: bytes, orig: bytes, spot: int) -> str:
        """"original", "ours" (at least one block is the test's) or "foreign"."""
        ours = foreign = False
        for s in range(0, len(now), SECT):
            _, o, k = self._block(now, orig, spot, s)
            ours, foreign = ours or o, foreign or k
        return "ours" if ours else ("foreign" if foreign else "original")

    def merge(self, now: bytes, orig: bytes, spot: int) -> tuple[bytes, int]:
        """The data to write back: the original for every block that is the test's, and what is
        there now for every other block. Returns (data, number of blocks kept as they are)."""
        out, kept = bytearray(orig), 0
        for s in range(0, len(now), SECT):
            out[s:s + SECT], _, k = self._block(now, orig, spot, s)
            if k:
                kept += 1
        return bytes(out), kept


def _holds_test_data(vol, chk, judge: _SpotJudge, p: int, original: bytes) -> bool:
    """Does a spot still hold test data? If it can't be read, assume so: its data must not be given up."""
    try:
        vol.read(chk, p, len(original))
    except WinIOError:
        return True
    return judge.state(bytes(chk.view[:len(original)]), original, p) == "ours"


def _read_around(vol, p: int, original: bytes) -> bytes:
    """A spot's content, read 4 KB at a time because it can't be read as a whole. Blocks that can't be read are
    given their original content, so that only those and the test's own blocks are changed."""
    out, small = bytearray(original), AlignedBuffer(SECT)
    try:
        for s in range(0, len(original), SECT):
            try:
                vol.read(small, p + s, SECT)
                out[s:s + SECT] = small.view
            except WinIOError:
                pass
    finally:
        small.free()
    return bytes(out)


def _held(vol, chk, p: int, n: int) -> str | None:
    """What a spot holds now (as a SHA-256), if it reads the same twice."""
    got = []
    for _ in range(2):
        try:
            vol.read(chk, p, n)
        except WinIOError:
            return None
        got.append(_sha(chk.view[:n]))
    return got[0] if got[0] == got[1] else None


def _note_left(json_path: str, left: dict) -> None:
    """Add to the saved data's details what each spot that didn't take its data back was left holding. If it still
    holds exactly that later, nothing was stored there since, and it is safe to try again."""
    try:
        with open(json_path, encoding="utf-8") as f:
            meta = json.load(f)
        _write_json_atomic(json_path, dict(meta, left=left))
    except (OSError, ValueError):
        pass                                   # then those spots are left as they are


SLOW_SPOTS = 8                         # later restore: spots read block by block in one go


def restore_backup(meta: dict, progress: Callable[[int, int], None] | None = None) -> tuple[bool, str]:
    """Put a leftover quick-test backup back on its card. Only spots that still hold this test's
    own data are written, so a backup can never overwrite a card that wasn't tested, or data
    written to the card since. The backup is deleted only once nothing more can be put back."""
    if not meta.get("_valid"):
        return False, "This saved data is incomplete or damaged, so it can't be put back safely."
    letter = backup_card_letter(meta)
    if not winio.is_testable_removable(letter) or letter in winio.app_drive_letters():
        return False, f"Insert the card or USB drive that was tested (it was drive {meta['letter'].upper()}:) and try again."
    info = winio.get_drive_info(letter)          # None if the test left the file system unreadable
    other = f"The drive in {letter}: is not the one that was being tested. Insert that drive and try again."
    if info is not None and meta.get("serial") and info.serial != meta["serial"]:
        return False, other
    if info is not None and meta.get("volume_serial") and info.volume_serial != meta["volume_serial"]:
        return False, other
    size, pos = meta["sample_size"], meta["positions"]
    skip = set(meta.get("skip", []))
    noisy = set(meta.get("noisy", []))
    was_left = meta.get("left", {})              # spots the drive corrupted, and what they held afterwards
    now_left = dict(was_left)
    judge = _SpotJudge(Pattern(meta["_run_id"], size), pos, size)
    src = vol = buf = chk = None
    nothing_needed = False
    try:
        # Opened so that no other program can change it until we are done.
        src = Handle(meta["_bin"], write=False, share=winio.FILE_SHARE_READ)
        buf = AlignedBuffer(size)
        chk = AlignedBuffer(size)
        h = hashlib.sha256()
        for i in range(len(pos)):
            src.seek(i * size)
            src.read(buf, size)
            h.update(buf.view)
        if h.hexdigest() != meta["bin_sha256"]:
            return False, "The saved data has changed since it was saved, so it can't be put back safely."
        try:
            vol = _LockedVolume(letter)
        except (WinIOError, RuntimeError) as e:
            return False, f"Could not open the drive in {letter}: ({winio.describe(e)})."
        if vol.length != meta["length"] or (vol.serial and meta.get("serial") and vol.serial != meta["serial"]):
            return False, f"The drive in {letter}: is not the one that was being tested. Insert that drive and try again."

        # 1. look at every spot first, and write nothing unless this test's data is really there
        todo, unknown, foreign = [], [], 0
        for i, p in enumerate(pos):
            if i in skip:
                continue
            src.seek(i * size)
            src.read(buf, size)
            try:
                vol.read(chk, p, size)
            except WinIOError:
                if not vol.alive():
                    return False, "The drive was disconnected. Insert it and try again."
                unknown.append(i)
                continue
            state = judge.state(bytes(chk.view), bytes(buf.view), p)
            if state == "ours" or state == "foreign" and was_left.get(str(i)) == _sha(chk.view):
                todo.append(i)
            elif state == "foreign" and i not in noisy:     # noisy: reads differently every time (fake)
                foreign += 1
        if not todo and foreign:
            # Nothing of this test is left anywhere readable, and something else is: a different card,
            # or this one was reformatted or used since. Unreadable spots don't change that.
            return False, (f"The drive in {letter}: doesn't hold this test's data any more, so nothing was "
                           "changed. It may be a different drive, or the drive was reformatted or used since, or is "
                           "faulty. If this is the drive that was tested, the app can't put the saved data back by itself, because "
                           "the drive no longer holds anything it can recognise; if you swapped drives, insert the "
                           "original drive and try again. The saved data is kept in the folder "
                           "%LOCALAPPDATA%\\FlashMemoryTester (files starting with quick-backup-); copy that folder if "
                           "you want to keep it. Once you don't need it, choose No next time to delete it.")
        if not todo and not unknown:
            nothing_needed = True
        # Blocks that can't be read are given their saved content back: what they hold can't be checked, and
        # they can't hold anything readable that would be lost. Reading them one by one can be very slow, so
        # only so many spots are done at a time; the saved data of the rest is kept for another try.
        todo = sorted(todo + unknown)

        # 2. put those spots back, highest first: on a wrap-around fake they land on lower ones,
        #    which are then fixed last
        refused = unconfirmed = left = slow = 0
        for k, i in enumerate(reversed(todo)):
            src.seek(i * size)
            src.read(buf, size)
            orig = bytes(buf.view)
            now = None
            for _ in range(2):                    # looked at again: other data here must never be overwritten
                try:
                    vol.read(chk, pos[i], size)
                    now = bytes(chk.view)
                    break
                except WinIOError:
                    if not vol.alive():
                        return False, "The drive was disconnected while restoring. Insert it and try again."
            holes = now is None
            if holes:
                slow += 1
                if slow > SLOW_SPOTS:
                    left += 1
                    continue
                now = _read_around(vol, pos[i], orig)
            if was_left.get(str(i)) == _sha(now):
                data, kept = orig, 0              # nothing was written here since the drive corrupted it
            else:
                data, kept = judge.merge(now, orig, pos[i])
            foreign += 1 if kept and i not in noisy else 0
            if data == now and not holes:
                st = "ok"                         # nothing of the test is here (any more)
            else:
                st = _put_back(vol, buf, chk, pos[i], data)
                for _ in range(2):
                    if st != "unconfirmed" or not _holds_test_data(vol, chk, judge, pos[i], orig):
                        break
                    st = _put_back(vol, buf, chk, pos[i], data)
            if st != "ok" and not kept and not holes:
                h = _held(vol, chk, pos[i], size)
                if h:
                    now_left[str(i)] = h
            if st in ("refused", "blocked", "locked"):
                if not vol.alive():
                    return False, "The drive was disconnected while restoring. Insert it and try again."
                refused += 1
            elif st == "unconfirmed":
                # Accepted, but not there. The saved data is still needed if the test's data is.
                if _holds_test_data(vol, chk, judge, pos[i], orig):
                    left += 1
                elif i not in noisy:
                    unconfirmed += 1
            if progress:
                progress(k + 1, len(todo))
        # 3. look once more before the saved data is given up
        if not (refused or left or foreign or unconfirmed):
            for i in todo:
                src.seek(i * size)
                src.read(buf, size)
                if i not in noisy and not _settled(vol, chk, pos[i], bytes(buf.view)):
                    if not vol.alive():
                        return False, "The drive was disconnected while restoring. Insert it and try again."
                    left += 1
    except WinIOError as e:
        return False, f"The saved data could not be read ({winio.describe(e)})."
    finally:
        for b in (buf, chk):
            if b:
                b.free()
        if vol:
            vol.close()
        if src:
            src.close()
    if nothing_needed:
        discard_backup(meta)                  # after the saved file was closed, so it can be deleted
        return True, "The drive already holds its original data, so nothing needed putting back."
    if now_left != was_left:
        _note_left(meta["_json"], now_left)
    if refused or left:
        return False, (f"{refused + left} spot(s) could not be put back. The saved data is kept, so you can try again. "
                       + RESTORE_ADVICE)
    if foreign or unconfirmed:
        msg = "The original data was put back, except in some places."
        if foreign:
            msg += (f" Parts of {foreign} spot(s) hold something else now and were left as they are. Either the drive was "
                    "used after the test, or it is faulty.")
        if unconfirmed:
            msg += f" {unconfirmed} spot(s) don't read back correctly, which usually means the drive is faulty or fake."
        return False, msg + (" Check that your files open. The saved data is kept in case it is still needed. Once your "
                             "files are safe, choose No next time to delete it.")
    discard_backup(meta)
    return True, "The drive's original data was put back."


def backup_card_letter(meta: dict) -> str:
    """Where the card a backup belongs to is now. Windows may give it another letter when it is put back:
    a card with the same device serial and size elsewhere is used. The serial is often blank or shared by
    every card in a reader, so the restore still checks the card's contents before writing anything."""
    letter = str(meta.get("letter", "")).upper()
    serial = meta.get("serial")
    if not serial:
        return letter
    exclude = winio.app_drive_letters()
    found = [d.letter for d in winio.list_removable_drives()
             if d.serial == serial and d.partition_length == meta.get("length") and d.letter not in exclude]
    return letter if letter in found or len(found) != 1 else found[0]


def quick_positions(length: int, n: int, size: int) -> list[int]:
    """Up to n non-overlapping, sector-aligned spots from near the start to the very end."""
    start = max(min(2**20, length // 64) // SECT * SECT, SECT)
    last = (length - size) // SECT * SECT
    if last < start:
        return []
    span = last - start
    n = max(1, min(n, span // size + 1))
    if n == 1:
        return [start]
    pos = sorted({start + (span * i // (n - 1)) // SECT * SECT for i in range(n)})
    out = [pos[0]]
    for p in pos[1:]:
        if p - out[-1] >= size:
            out.append(p)
    return out


class QuickTest(_Base):
    mode = "quick"

    def __init__(self, drive, on_event, cancel, samples: int = QUICK_SAMPLES):
        super().__init__(drive, on_event, cancel)
        self.n = samples
        self.size = QUICK_SAMPLE_SIZE
        self.vol: _LockedVolume | None = None

    def device_alive(self) -> bool:
        return self.vol.alive() if self.vol else winio.device_present(self.drive.letter)

    def _mark(self, i: int, status: str):
        self.res.cells[i] = status
        self.emit("cell", index=i, status=status)

    def _run(self):
        res = self.res
        res.sample_size = self.size
        now = winio.get_drive_info(self.drive.letter)
        if now is None:
            raise DeviceDisconnected()
        if now.write_protected:
            raise WriteProtected()
        if not self.drive.same_card(now) or not winio.is_testable_removable(self.drive.letter) \
                or self.drive.letter in winio.app_drive_letters():
            raise RuntimeError(f"Drive {self.drive.letter}: is no longer the drive you confirmed, so nothing was "
                               "changed. Check the drive and start the test again.")
        folder = winio.app_data_folder()
        free = shutil.disk_usage(folder).free
        if free < QUICK_PC_SPACE:
            raise PCDiskFull(folder, free)
        try:
            vol = self.vol = _LockedVolume(self.drive.letter)
        except WinIOError as e:
            self.io_error(e)
            raise
        # The card could have been swapped in the moment before it was locked.
        if (now.partition_length and vol.length != now.partition_length) or \
                (vol.serial and now.serial and vol.serial != now.serial):
            vol.close()
            self.vol = None
            raise RuntimeError(f"Drive {self.drive.letter}: is no longer the drive you confirmed, so nothing was "
                               "changed. Check the drive and start the test again.")
        bin_path = json_path = None
        buf = exp = backup = None
        pos: list[int] = []
        unreadable: set[int] = set()       # never written to, never restored
        unsteady: set[int] = set()         # those of them that read without an error, but differently each time
        touched = self._touched = set()    # spots that a write may have reached
        self._left = {}
        try:
            bin_path, json_path = _backup_paths(self.run_id)
            buf = AlignedBuffer(self.size)
            exp = AlignedBuffer(self.size)
            length = vol.length
            pos = quick_positions(length, self.n, self.size)
            if len(pos) < 2:
                raise RuntimeError("This drive is too small for the quick test. Use the full test.")
            self.n = res.samples = len(pos)
            res.planned_bytes = self.n * self.size
            res.cells = ["untested"] * self.n
            self.emit("cells", cells=list(res.cells))
            res.drive["partition_length"] = length
            res.drive["sample_positions"] = pos

            # 0. can we read at all?
            small = AlignedBuffer(SECT)
            try:
                vol.read(small, pos[0], SECT)
            except WinIOError as e:
                self.io_error(e)              # unplugged raises its own error
                raise RuntimeError(f"The drive could not be read, so it was not tested. ({winio.describe(e)})") from e
            finally:
                small.free()

            # 1. save the original contents of every spot (kept on this PC until restored)
            self.phase("Saving the drive's original data", 2 * self.n * self.size)
            t0 = time.time()
            noisy = self._noisy = []
            again = AlignedBuffer(self.size)
            saved = hashlib.sha256()                 # of the data as it came off the card
            try:
                try:
                    with open(bin_path, "w+b") as f:
                        for i, p in enumerate(pos):
                            self.check_cancel()
                            try:
                                self._read(buf, p, len(unreadable))
                            except WinIOError as e:
                                if e.errno == ERROR_ACCESS_DENIED:
                                    raise QuickTestBlocked(winio.describe(e)) from e
                                unreadable.add(i)
                                buf.view[:] = bytes(self.size)
                            f.write(buf.view)
                            self.progress((i + 1) * self.size, 2 * self.n * self.size, t0)
                        # Read everything again: a drive that misreads without an error must not get wrong data
                        # back as its "original". Done after all spots, so it doesn't come from the reader's memory.
                        for i, p in enumerate(pos):
                            self.check_cancel()
                            f.seek(i * self.size)
                            data = f.read(self.size)
                            if i not in unreadable:
                                try:
                                    sure, unsure, noise = self._confirm(p, data, again, pos[(i + self.n // 2) % self.n])
                                except WinIOError as e:
                                    if e.errno == ERROR_ACCESS_DENIED:
                                        raise QuickTestBlocked(winio.describe(e)) from e
                                    sure, unsure, noise = bytes(self.size), 0, 0
                                    unreadable.add(i)
                                if noise >= 0.98 * (self.size // SECT):
                                    noisy.append(i)      # a fake's missing memory: different noise on every read
                                elif unsure:
                                    unreadable.add(i)    # its real content isn't known, so it must not be changed
                                    unsteady.add(i)
                                if sure != data:
                                    f.seek(i * self.size)
                                    f.write(sure)
                                    data = sure
                            saved.update(data)
                            self.progress((self.n + i + 1) * self.size, 2 * self.n * self.size, t0)
                        f.flush()
                        os.fsync(f.fileno())
                except OSError as e:
                    if _disk_full(e):
                        raise PCDiskFull(os.path.dirname(bin_path)) from e
                    raise
            finally:
                again.free()
            # From now until it is restored, no other program can change the saved data.
            backup = Handle(bin_path, write=False, share=winio.FILE_SHARE_READ)
            h = hashlib.sha256()
            for i in range(self.n):
                backup.seek(i * self.size)
                backup.read(buf, self.size)
                h.update(buf.view)
            self._bin_sha = h.hexdigest()
            if self._bin_sha != saved.hexdigest():   # changed between saving and locking it
                raise RuntimeError("The drive's data saved on this PC was changed by another program, so the test "
                                   "was stopped before anything on the drive was changed.")
            meta = {"version": BACKUP_VERSION, "letter": self.drive.letter, "serial": self.drive.serial,
                    "label": self.drive.label, "volume_serial": self.drive.volume_serial,
                    "length": length, "bin_sha256": self._bin_sha, "positions": pos,
                    "skip": sorted(unreadable), "noisy": noisy, "sample_size": self.size,
                    "created": datetime.now().isoformat(timespec="seconds")}
            _write_json_atomic(json_path, meta)

            # Can we write at all? Write one block back with its own content, now that it is known and saved.
            self.phase("Checking the drive can be written to", 0)
            first = next((i for i in range(self.n) if i not in unreadable and i not in noisy),
                         next((i for i in range(self.n) if i not in unreadable), None))
            if first is not None:
                backup.seek(first * self.size)
                backup.read(buf, self.size)
                want = bytes(buf.view[:SECT])
                try:
                    vol.write(buf, pos[first], SECT)
                    touched.add(first)        # a drive can corrupt this write too, so it is checked at the end
                except WinIOError as e:
                    try:
                        vol.read(exp, pos[first], SECT)
                        changed = bytes(exp.view[:SECT]) != want and first not in noisy    # then it is put back
                    except WinIOError:
                        changed = e.errno != ERROR_ACCESS_DENIED
                    if changed:
                        touched.add(first)
                    self.io_error(e)          # unplugged / write-protected raise their own errors
                    if e.errno == ERROR_ACCESS_DENIED:
                        if winio.removable_writes_denied():
                            raise WritesDeniedByPolicy() from e
                        raise QuickTestBlocked(winio.describe(e)) from e
                    raise RuntimeError("The drive refused a test write, so it was not tested. The drive may be faulty or "
                                       f"locked. ({winio.describe(e)})") from e

            # 2. write the test pattern everywhere first, so wrap-around shows up
            pat = Pattern(self.run_id, self.size)
            self.phase("Writing test data", self.n * self.size)
            t0 = time.time()
            written = 0
            write_failed: set[int] = set()
            errors = unreadable - unsteady        # spots where the drive reported a problem itself
            unwritten: set[int] = set()           # the drive locked itself before these
            for i, p in enumerate(pos):
                if self.cancel.is_set():
                    res.cancelled = True
                    break
                if i in unreadable:
                    continue
                pat.fill(buf, p, self.size)
                touched.add(i)
                try:
                    self._write(buf, p)
                except WriteProtected:
                    if not written:
                        raise
                    self._locked_itself(written)
                    unwritten = set(range(i, self.n)) - unreadable
                    break
                except WinIOError as e:
                    if e.errno == ERROR_ACCESS_DENIED:
                        # Blocked (security software), not a fault of the card: no verdict.
                        raise WritesBlockedMidway() from e
                    res.write_errors += 1
                    errors.add(i)
                    write_failed.add(i)          # may still be partly written: restored like the rest
                    if res.write_errors == 1:
                        res.notes.append(f"First write error: {e}")
                written += self.size
                self._mark(i, "written")
                self.progress(written, self.n * self.size, t0)
            res.write_seconds = time.time() - t0
            ok_bytes = written - len(write_failed) * self.size
            res.write_speed = ok_bytes / res.write_seconds if res.write_seconds else 0
            attempted = [i for i in range(self.n) if i not in unreadable]
            if attempted and not res.cancelled and all(i in write_failed for i in attempted):
                res.notes.insert(0, "The drive refused every test write.")
                res.writes_refused = True

            # 3. read every spot back
            if not res.cancelled:
                self.phase("Checking test data", self.n * self.size)
                t0 = time.time()
                good_t, good_n = 0.0, 0
                all_sectors = self.size // SECT
                proved = 0
                for i, p in enumerate(pos):
                    if self.cancel.is_set():
                        res.cancelled = True
                        break
                    tc = time.time()
                    if i in unwritten:
                        continue
                    if i in unreadable:
                        res.read_errors += i not in unsteady
                        res.garbage_sectors += all_sectors
                        bad = all_sectors
                    else:
                        pat.fill(exp, p, self.size)
                        want, got = bytes(exp.view), None
                        for attempt in range(2 if proved < REREAD_MAX else 1):
                            try:
                                vol.read(buf, p, self.size)
                                got = bytes(buf.view)
                            except WinIOError as e:
                                self.io_error(e)
                                if e.errno == ERROR_ACCESS_DENIED:
                                    raise WritesBlockedMidway() from e
                                got = None
                            if got == want:
                                res.rereads += attempt
                                break
                        else:
                            proved += 1
                        if got is None:
                            errors.add(i)
                            res.read_errors += 1
                            res.garbage_sectors += all_sectors
                            bad = all_sectors
                        else:
                            bad = pat.compare(got, want, p, res)
                            if bad and i not in write_failed:   # a refused write isn't an ignored one
                                backup.seek(i * self.size)
                                backup.read(exp, self.size)
                                self._count_unchanged(got, bytes(exp.view), want)
                    if i in write_failed and bad == 0:
                        bad = all_sectors
                    res.checked_samples += 1
                    res.tested_bytes = res.checked_samples * self.size
                    if bad == 0:
                        good_t += time.time() - tc
                        good_n += self.size
                        self._mark(i, "good")
                    else:
                        res.bad_bytes += bad * SECT
                        self._mark(i, "bad" if bad >= all_sectors * 0.98 else "partial")
                    self.progress((i + 1) * self.size, self.n * self.size, t0)
                res.read_seconds = time.time() - t0
                res.error_samples = len(errors)
                # Every spot still holds exactly what it held before the test: writes are being ignored.
                bad_sectors = res.bad_bytes // SECT
                if res.checked_samples and not good_n and bad_sectors and \
                        res.unchanged_sectors >= 0.9 * bad_sectors:
                    res.writes_ignored = True
                res.read_speed = res.tested_bytes / res.read_seconds if res.read_seconds else 0
                res.read_speed_good = good_n / good_t if good_t else 0

            # 4. look for wrap-around: data written high up that lands lower down
            if not res.cancelled:
                self._probe_wraparound(pos, unreadable | unwritten, pat)
            if res.rereads:
                if res.rereads >= SHAKY and not res.bad_bytes and not res.write_errors and not res.cancelled:
                    raise Shaky(res.rereads)
                res.notes.append(REREAD_NOTE.format(res.rereads))
        finally:
            restored = not touched
            if touched:
                # 5. put the original data back (also after errors, cancel or a disconnect)
                try:
                    restored = self._restore(vol, pos, backup, buf, exp, unreadable)
                except Exception as e:  # noqa: BLE001
                    res.notes.append(f"Original data could not be put back automatically ({_error_text(e)}).")
            if backup:
                backup.close()            # before the saved data can be deleted
            if restored:              # restored, or nothing was ever written: the backup isn't needed
                for p in (bin_path, json_path):
                    try:
                        if p:
                            os.remove(p)
                    except OSError:
                        pass
            else:
                res.backup_kept = True
                if self._left:
                    _note_left(json_path, self._left)
                res.notes.insert(0, "Some of the drive's original data could not be put back. It is saved on "
                                    "this PC, and the app offers to put it back (also the next time it starts) "
                                    "when the drive that was tested is in. Don't use the drive until then.")
            res.unreadable_samples = len(unreadable - unsteady)
            res.unsteady_samples = len(unsteady)
            if res.cells:                          # after restoring, which can find more faulty spots
                res.bad_samples = sum(c in ("bad", "partial") for c in res.cells)
                first_bad = next((i for i, c in enumerate(res.cells) if c in ("bad", "partial")), None)
                if first_bad is not None and pos:
                    res.first_bad_offset = pos[first_bad]
                    res.last_good_before_bad = pos[first_bad - 1] + self.size if first_bad > 0 else 0
            for b in (buf, exp):
                if b:
                    b.free()
            vol.close()
            self.vol = None

    def _read(self, buf, p: int, proved: int = 0):
        """Read a spot. An error must show twice, so that one glitch doesn't condemn a drive."""
        for attempt in range(2 if proved < REREAD_MAX else 1):
            try:
                self.vol.read(buf, p, self.size)
                self.res.rereads += attempt
                return
            except WinIOError as e:
                self.io_error(e)
                if attempt or proved + 1 >= REREAD_MAX or e.errno == ERROR_ACCESS_DENIED:
                    raise

    def _write(self, buf, p: int):
        """Write a spot. An error must show three times, however many spots have failed already (V10)."""
        tries = 3
        for attempt in range(tries):
            try:
                self.vol.write(buf, p, self.size)
                self.res.rereads += attempt > 0
                return
            except WinIOError as e:
                self._write_error(e, attempt == tries - 1)
                if attempt == tries - 1 or e.errno == ERROR_ACCESS_DENIED:
                    raise
            self.cancel.wait(RETRY_WAIT)

    def _locked_itself(self, written: int = 0):
        """A drive that took data and then says it is write-protected: failing drives do that to themselves."""
        self.res.write_errors += 1
        self.res.notes.append("The drive made itself write-protected during the test. Drives do that when they fail. (On a "
                              "full-size SD card, also check the small lock switch.)")

    def _confirm(self, p: int, first: bytes, buf, elsewhere: int) -> tuple[bytes, int, int]:
        """Read a spot again, and a third time if that differs. Returns the content that came back at least twice,
        how many blocks never did, and how many of those were noise: nothing in common from one read to the next."""
        self._read(buf, p)
        second = bytes(buf.view)
        if second == first:
            return first, 0, 0
        try:
            self.vol.read(buf, elsewhere, self.size)     # so the third read isn't the second one from the reader's memory
        except WinIOError as e:
            self.io_error(e)
        self._read(buf, p)
        third = bytes(buf.view)

        def unrelated(x, y):
            return (int.from_bytes(x, "big") ^ int.from_bytes(y, "big")).to_bytes(SECT, "big").count(0) < SECT / 2
        out, unsure, noise = bytearray(first), 0, 0
        for s in range(0, self.size, SECT):
            a, b, c = (x[s:s + SECT] for x in (first, second, third))
            if a != b and a != c:
                if b == c:
                    out[s:s + SECT] = b
                else:
                    unsure += 1
                    noise += unrelated(a, b) and unrelated(b, c)
        return bytes(out), unsure, noise

    def _count_unchanged(self, got: bytes, original: bytes, expected: bytes):
        for s in range(0, len(got), SECT):
            g = got[s:s + SECT]
            if g != expected[s:s + SECT] and g == original[s:s + SECT]:
                self.res.unchanged_sectors += 1

    def _probe_wraparound(self, pos: list[int], unreadable: set[int], pat: Pattern):
        """Many fakes ignore the top address bits, so a write at position Y really lands at
        Y mod 2^k. Read one sector at each such lower address; finding a test stamp there
        that belongs to Y proves wrap-around and gives the real capacity."""
        res = self.res
        probes = []
        for i, y in enumerate(pos):
            if i in unreadable:
                continue
            k = 20
            while (1 << k) < y:
                c = y % (1 << k)
                if c >= SECT and not any(p <= c < p + self.size for p in pos):
                    probes.append(c)
                k += 1
        probes = sorted(set(probes))
        if not probes:
            return
        self.phase("Checking for wrap-around", len(probes) * SECT)
        t0 = time.time()
        small = AlignedBuffer(SECT)
        found, owners = Counter(), set()
        try:
            for j, c in enumerate(probes):
                self.check_cancel()
                try:
                    self.vol.read(small, c, SECT)
                except WinIOError as e:
                    self.io_error(e)
                    continue
                stamp = pat.stamp_of(small.view)
                if stamp is not None and stamp != c:
                    found[stamp - c] += 1
                    owners.add(stamp)
                if j % 64 == 0:
                    self.progress((j + 1) * SECT, len(probes) * SECT, t0)
        finally:
            small.free()

        everything = pat.aliases + found
        res.alias_distances = [[d, n] for d, n in everything.most_common(10)]
        period = min((d for d in found if d > 0), default=None) or alias_period(pat.aliases)
        if not period:
            return
        if not self._wraps(period, pos, unreadable, pat):
            # Something is in the wrong place, but not everywhere, as it would be on a wrap-around fake: a fault.
            for i, y in enumerate(pos):
                if res.cells[i] == "good" and any(y <= s < y + self.size for s in owners):
                    self._mark(i, "bad")
                    res.bad_bytes += self.size
            return
        period = self._smallest_period(period, pos, unreadable, pat)
        res.alias_period = period
        res.aliased_sectors += sum(found.values())
        # Spots at or above the real capacity only "worked" by overwriting real storage.
        for i, y in enumerate(pos):
            if y + self.size > period and res.cells[i] == "good":
                self._mark(i, "bad")
                res.bad_bytes += self.size

    def _wraps(self, period: int, pos: list[int], unreadable: set[int], pat: Pattern) -> bool:
        """If the drive really wraps around at this distance, the data of the highest spots (written last) shows up
        that far below them. One misplaced block proves nothing."""
        hits = looked = 0
        buf = AlignedBuffer(SECT)
        try:
            for y in [p for i, p in enumerate(pos) if i not in unreadable and p - period >= SECT][-8:]:
                self.check_cancel()
                looked += 1
                try:
                    self.vol.read(buf, y - period, SECT)
                except WinIOError as e:
                    self.io_error(e)
                    continue
                hits += pat.stamp_of(buf.view) == y
        finally:
            buf.free()
        return looked > 0 and hits >= looked / 2

    def _smallest_period(self, period: int, pos: list[int], unreadable: set[int], pat: Pattern) -> int:
        """The distance found can be several times the real capacity. The highest spot was written last, so its data
        also shows up one real capacity lower: look there for every size that fits the distance, smallest first."""
        tops = [p for i, p in enumerate(pos) if i not in unreadable][-3:]
        buf = AlignedBuffer(SECT)
        try:
            for k in range(period // MIN_REAL_SIZE, 1, -1):
                if period % (k * SECT):
                    continue
                self.check_cancel()
                for y in tops:
                    if y - period // k < SECT:
                        continue
                    try:
                        self.vol.read(buf, y - period // k, SECT)
                    except WinIOError as e:
                        self.io_error(e)
                        continue
                    if pat.stamp_of(buf.view) == y:
                        return period // k
        finally:
            buf.free()
        return period

    def _restore(self, vol, pos, backup, buf, chk, unreadable) -> bool:
        """Put the original data of every spot that was written back. Returns False if the saved data must be kept, because any spot
        doesn't hold its original data after retrying. The only exception is a fake's missing memory (noisy),
        which never held any."""
        res = self.res
        res.restore_problems = 0
        refused = keep = lost = 0
        noisy = set(self._noisy)
        judge = _SpotJudge(Pattern(self.run_id, self.size), pos, self.size)
        self.phase("Restoring the drive's original data", len(pos) * self.size)
        t0 = time.time()
        data = []
        h = hashlib.sha256()
        for i in range(len(pos)):
            backup.seek(i * self.size)
            backup.read(buf, self.size)
            data.append(bytes(buf.view))
            h.update(data[-1])
        if h.hexdigest() != self._bin_sha:
            res.notes.append("The saved original data changed during the test, so it was not written back.")
            return False
        # Is this still the drive that was tested? Another one would hold neither the test's data nor the original.
        foreign = same = 0
        for i, p in enumerate(pos):
            if i in unreadable or i in noisy:
                continue
            try:
                vol.read(chk, p, self.size)
            except WinIOError:
                if not vol.alive():
                    raise DeviceDisconnected()
                continue
            state = judge.state(bytes(chk.view), data[i], p)
            if state == "ours":
                break
            foreign += state == "foreign"
            same += state == "original" and _telling(data[i])
        else:
            if foreign and same < max(2, foreign):
                res.notes.append("The drive held neither the test's data nor its original data, so nothing was written to "
                                 "it. It may have been swapped, or stopped working properly. The saved original data is kept. If this "
                                 "is the drive that was tested, the app can't put it back by itself, because the drive no "
                                 "longer holds anything it can recognise; if you swapped drives, insert the original one.")
                return False
        # Highest spots first: on a wrap-around fake they land on lower ones, which are then fixed last.
        locked = broke = False
        for k, i in enumerate(reversed(range(len(pos)))):
            if i not in self._touched:
                continue
            st = _put_back(vol, buf, chk, pos[i], data[i])
            for _ in range(2):                    # three tries at every spot, like the test writes (V10)
                if st != "refused" or not vol.alive():
                    break
                time.sleep(RETRY_WAIT)
                st = _put_back(vol, buf, chk, pos[i], data[i])
            if st in ("refused", "blocked", "locked"):
                if not vol.alive():
                    raise DeviceDisconnected()
                refused += 1
                locked, broke = locked or st == "locked", broke or st == "refused"
            elif st == "unconfirmed" and (i not in noisy or _holds_test_data(vol, chk, judge, pos[i], data[i])):
                for _ in range(2):
                    st = _put_back(vol, buf, chk, pos[i], data[i])
                    if st == "ok":
                        break
                if st != "ok" and (i not in noisy or _holds_test_data(vol, chk, judge, pos[i], data[i])):
                    res.restore_problems += 1
                    keep += 1
                    if res.cells[i] == "good":
                        lost += 1
                        self._mark(i, "bad")
                        res.bad_bytes += self.size
            self.progress((k + 1) * self.size, len(pos) * self.size, t0)
        # Look once more before the saved data is given up: a drive can repeat from memory what it didn't store.
        if not refused and not keep:
            for i in sorted(self._touched - noisy):
                if not _settled(vol, chk, pos[i], data[i]):
                    if not vol.alive():
                        raise DeviceDisconnected()
                    res.restore_problems += 1
                    keep += 1
                    if res.cells[i] == "good":
                        lost += 1
                        self._mark(i, "bad")
                        res.bad_bytes += self.size
        if keep:
            for i in self._touched - noisy:
                if not _settled(vol, chk, pos[i], data[i]):
                    held = _held(vol, chk, pos[i], self.size)
                    if held:
                        self._left[str(i)] = held
        if locked and not res.write_errors:
            self._locked_itself()
        elif broke:
            res.write_errors += 1                # the drive's own error, so it can't pass
        if refused:
            res.notes.append(f"{refused} spot(s) could not be written back.")
        if keep:
            res.notes.append(f"{keep} spot(s) did not take their original data back.")
        if lost:
            res.notes.append(f"{lost} spot(s) that passed the test could not store their original data again "
                             "afterwards, so the drive is faulty there.")
        return refused == 0 and keep == 0
