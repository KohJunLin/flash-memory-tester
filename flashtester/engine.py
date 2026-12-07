"""Test engine. Two modes:

* FullTest  - fills all free space with files of stamped data, then reads every
              byte back. Exact, safe for existing files, slow. Samples what it has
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

from . import winio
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
START_SLACK = 64 * 1024 * 1024         # test data this close to the start of the free space counts as at the start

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
    started: str = ""
    finished: str = ""
    completed: bool = False
    cancelled: bool = False
    disconnected: bool = False
    fatal_error: str | None = None
    error_kind: str = ""                       # "blocked" (security software), "in_use" (card busy), or ""
    planned_bytes: int = 0                     # bytes the test set out to cover (the map's full width)
    existing_bytes: int = 0                    # full mode: space already used by files when the test began
    writes_ignored: bool = False               # the card returned unchanged content after being written
    unchanged_sectors: int = 0                 # failed sectors that still held their pre-test content
    checks: int = 0                            # full mode: checks done while the drive was being filled
    check_written: int = 0                     # last such check: bytes written by then, spots read, spots lost
    check_spots: int = 0
    check_lost: int = 0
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
    except OSError:
        return False
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400)


def _remove_link(path: str) -> None:
    """Remove a link itself, never what it points to."""
    try:
        os.rmdir(path)           # directory link or junction
    except OSError:
        os.unlink(path)


def _remove_any(path: str) -> None:
    """Delete a file, folder tree or link on the card without following links."""
    if _is_link(path):
        _remove_link(path)
    elif os.path.isdir(path):
        shutil.rmtree(path, onerror=_force_remove)
    elif os.path.lexists(path):
        _force_remove(os.remove, path, None)


def wipe_drive(drive: winio.DriveInfo, log: Event | None = None) -> None:
    """Delete everything at the root of the card except System Volume Information."""
    root = drive.root
    for name in os.listdir(root):
        if name.lower() == "system volume information":
            continue
        try:
            _remove_any(os.path.join(root, name))
        except OSError as e:
            # Without the file's name: it belongs to the card's owner and would end up in the report.
            reason = (e.strerror or "unknown error").rstrip(".")
            raise OSError(e.errno, f"A file or folder on the drive could not be deleted ({reason})") from e
    if log:
        log("log", text="Deleted existing files on the drive.")


def _force_remove(func, path, exc):
    """rmtree error handler: clear read-only and retry a delete. Anything else (such as rmtree
    refusing to follow a link) is raised, never ignored."""
    if func not in (os.remove, os.unlink, os.rmdir):
        raise exc[1] if isinstance(exc, tuple) and exc[1] else OSError(f"Could not delete {path}")
    if not _is_link(path):
        try:
            os.chmod(path, 0o666, follow_symlinks=False)
        except (OSError, NotImplementedError):
            pass
    func(path)


class FullTest(_Base):
    mode = "full"

    def __init__(self, drive, on_event, cancel, wipe_first: bool = False):
        super().__init__(drive, on_event, cancel)
        self.wipe_first = wipe_first
        self.dir = os.path.join(drive.root, TEST_DIR)

    def _run(self):
        res = self.res
        self._own_dir = False
        try:
            try:
                # The card may have been swapped, or the letter reused, since the user confirmed.
                now = winio.get_drive_info(self.drive.letter)
                if now is None:
                    raise DeviceDisconnected()
                if not self.drive.same_card(now) or not winio.is_testable_removable(self.drive.letter):
                    raise RuntimeError(f"Drive {self.drive.letter}: is no longer the drive you confirmed, so "
                                       "nothing was deleted or changed. Check the drive and start the test again.")
                if self.wipe_first:
                    self.phase("Deleting existing files", 0)
                    wipe_drive(self.drive, self.emit)
                self._reset_allocation()
                self._own_dir = True             # from here on, the test folder is this run's to tidy up
                _remove_any(self.dir)
                os.mkdir(self.dir)               # fails if anything appeared there meanwhile
                self._check_test_dir()
            except OSError as e:
                self.io_error(e)
                raise

            fresh = winio.get_drive_info(self.drive.letter)
            if fresh is None:
                raise DeviceDisconnected()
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
            if res.stopped_early and not res.bad_bytes:
                raise RuntimeError("Data that could not be read while the drive was being filled was fine when it was "
                                   "read again, so the test has no clear result. The connection may be unreliable: "
                                   "try another USB port or card reader and run the test again.")
        finally:
            for attempt in range(3 if self._own_dir else 0):
                if attempt == 0:
                    self.emit("phase", name="Removing test files", total=0)
                try:
                    _remove_any(self.dir)
                    break
                except OSError as e:
                    if not self.device_alive() or attempt == 2:
                        res.notes.append(f"The test folder {TEST_DIR} could not be removed from the drive "
                                         f"({winio.describe(e)}). You can delete it yourself.")
                        break
                    time.sleep(1)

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
                    h = Handle(path, write=False)
                except WinIOError as e:
                    self.io_error(e)
                    try:
                        h = Handle(path, write=False)
                    except WinIOError as e2:
                        self.io_error(e2)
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
                                outcome = unreadable
                                continue
                            got = bytes(buf.view)
                            bad = 0 if got == want else sum(
                                got[s:s + SECT] != want[s:s + SECT] for s in range(0, CHECK_SIZE, SECT))
                            if bad < n_sect / 2:              # a few bad blocks are a fault, not missing memory
                                outcome = good
                                break
                            outcome = lost
                        outcome.add(p)
                finally:
                    h.close()
        finally:
            buf.free()
            if exp:
                exp.free()
        n, gone = len(good) + len(lost) + len(unreadable), len(lost) + len(unreadable)
        res.checks += 1
        res.check_written, res.check_spots, res.check_lost = off, n, gone
        stop = gone >= STOP_SHARE * n and gone / n * off >= STOP_BYTES
        if stop:
            res.stopped_early = True
            # Was it there before, and did the oldest data go first? Then the drive is making room for new
            # data: its memory is full. Failing memory doesn't lose data in the order it was written.
            oldest = sorted(good | lost | unreadable)[:len(lost)]
            res.displaced = bool(good) and len(lost & self._seen_good) >= 4 and not unreadable and \
                sum(p in lost for p in oldest) >= 0.9 * len(lost)
        self._seen_good |= good
        return stop

    def _write(self, total: int):
        res = self.res
        pat = Pattern(self.run_id, FULL_CHUNK)
        buf = AlignedBuffer(FULL_CHUNK)
        files, off, idx = [], 0, 0
        self._seen_good: set[int] = set()
        next_check = CHECK_FIRST
        may_stop = None                       # only known once the first file is written
        self.phase("Writing test data", total)
        t0 = time.time()
        last_cell = -1
        try:
            stop = False
            while off < total and not stop:
                size = min(FILE_SIZE, total - off)
                path = os.path.join(self.dir, f"{idx:04d}.dat")
                try:
                    h = Handle(path, write=True, create=True)
                except WinIOError as e:
                    self.io_error(e)
                    res.write_errors += 1
                    res.notes.append(f"A test file could not be created at {winio.fmt_gb(off)}: {winio.describe(e)}")
                    break
                pos = 0
                try:
                    while pos < size:
                        if self.cancel.is_set():
                            stop = True
                            res.cancelled = True
                            break
                        pat.fill(buf, off + pos, FULL_CHUNK)
                        try:
                            h.write(buf, FULL_CHUNK)
                        except WinIOError as e:
                            if e.errno in (winio.ERROR_DISK_FULL, winio.ERROR_HANDLE_DISK_FULL):
                                res.notes.append(f"The drive ran out of space after {winio.fmt_gb(off + pos)}.")
                            else:
                                self.io_error(e)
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
                    may_stop = self._at_start(files[0][0])
                    if not may_stop and total > CHECK_FIRST:
                        res.notes.append("Windows did not start writing at the beginning of the free space, so the "
                                         "test could not stop early. If it took long, unplug the drive, plug it in "
                                         "again and close other programs using it before the next test.")
                if may_stop and not stop and next_check <= off < 0.9 * total:
                    tc = time.time()
                    stop = self._check_so_far(files, off, pat)
                    t0 += time.time() - tc            # not part of the write speed
                    next_check = off * (CHECK_GROWTH_LOSS if res.check_lost else CHECK_GROWTH)
        finally:
            buf.free()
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
                    h = Handle(path, write=False)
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
                        try:
                            h.read(buf, FULL_CHUNK)
                            got = bytes(buf.view)
                            pat.fill(exp, abs_pos, FULL_CHUNK)
                            bad = pat.compare(got, bytes(exp.view), abs_pos, res)
                        except WinIOError as e:
                            self.io_error(e)            # raises if the card has gone away
                            unreadable(abs_pos)
                            bad = all_sectors
                            h.seek(pos + FULL_CHUNK)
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
            fb = res.first_bad_offset
            for path, foff, fsize in files:
                if fb is not None and foff <= fb < foff + fsize:
                    res.first_bad_place = winio.file_place(path, fb - foff)


# ------------------------------------------------------------------ quick test
# Runs as the signed-in user: Windows lets the user lock a removable volume and read/write it
# directly through its drive letter (\\.\X:). No administrator rights are involved, so nothing
# here crosses a privilege boundary. Security software (e.g. Acronis Active Protection) may
# still refuse the raw writes; a write check before the test catches that with nothing changed.
QUICK_SAMPLES = 256
QUICK_SAMPLE_SIZE = 1024 * 1024
BACKUP_PREFIX = "quick-backup-"
BACKUP_VERSION = 2
ERROR_ACCESS_DENIED = 5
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
DISK_FULL_ERRORS = (39, 112)                   # ERROR_HANDLE_DISK_FULL, ERROR_DISK_FULL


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
        skip = meta.get("skip", [])
        return (meta.get("version") == BACKUP_VERSION and size == QUICK_SAMPLE_SIZE
                and isinstance(length, int) and length > 0
                and isinstance(meta["letter"], str) and len(meta["letter"]) == 1 and meta["letter"].isalpha()
                and isinstance(meta["bin_sha256"], str) and len(meta["bin_sha256"]) == 64
                and isinstance(pos, list) and len(pos) >= 2 and pos == quick_positions(length, QUICK_SAMPLES, size)
                and isinstance(skip, list) and all(isinstance(i, int) and 0 <= i < len(pos) for i in skip))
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
        except Exception:  # noqa: BLE001 - unreadable or malformed: offered for deletion only
            meta = {}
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


def _put_back(vol, buf, chk, pos: int, original: bytes) -> str:
    """Write a spot's original data back and read it again. Returns "ok" (holds its original data),
    "unconfirmed" (the write was accepted but it reads back differently, as on a fake or faulty
    area that can't store data) or "refused" (the write failed and the spot doesn't hold its
    original data, e.g. a test write that only partly landed)."""
    n = len(original)
    buf.view[:n] = original
    try:
        vol.write(buf, pos, n)
        accepted = True
    except WinIOError:
        accepted = False
    try:
        vol.read(chk, pos, n)
        same = bytes(chk.view[:n]) == original
    except WinIOError:
        same = False
    return "ok" if same else ("unconfirmed" if accepted else "refused")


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

    def _is_ours(self, now: bytes, orig: bytes, spot: int, s: int) -> bool:
        blk = now[s:s + SECT]
        own = self.pat.block(spot, s)
        if blk == own:
            return True
        st = self.pat.stamp_of(now, s)
        if st is not None:
            k = bisect.bisect_right(self.pos, st) - 1
            if k >= 0 and st < self.pos[k] + self.size and (st - self.pos[k]) % SECT == 0 \
                    and blk == self.pat.block(self.pos[k], st - self.pos[k]):
                return True                                      # aliased from another spot
        # partly landed: every 512-byte piece is either the original or the test's, some the test's
        hit = False
        for q in range(0, SECT, self.PART):
            piece = blk[q:q + self.PART]
            if piece == own[q:q + self.PART]:
                hit = hit or piece != orig[s + q:s + q + self.PART]
            elif piece != orig[s + q:s + q + self.PART]:
                return False
        return hit

    def state(self, now: bytes, orig: bytes, spot: int) -> str:
        """"original", "ours" (at least one block is the test's) or "foreign"."""
        ours = foreign = False
        for s in range(0, len(now), SECT):
            if now[s:s + SECT] == orig[s:s + SECT]:
                continue
            if self._is_ours(now, orig, spot, s):
                ours = True
            else:
                foreign = True
        return "ours" if ours else ("foreign" if foreign else "original")

    def merge(self, now: bytes, orig: bytes, spot: int) -> tuple[bytes, int]:
        """The data to write back: the original for every block that is the test's, and what is
        there now for every other block. Returns (data, number of blocks kept as they are)."""
        out, kept = bytearray(orig), 0
        for s in range(0, len(now), SECT):
            if now[s:s + SECT] != orig[s:s + SECT] and not self._is_ours(now, orig, spot, s):
                out[s:s + SECT] = now[s:s + SECT]
                kept += 1
        return bytes(out), kept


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
            if state == "ours":
                todo.append(i)
            elif state == "foreign" and i not in noisy:     # noisy: reads differently every time (fake)
                foreign += 1
        if not todo and foreign:
            # Nothing of this test is left anywhere readable, and something else is: a different card,
            # or this one was reformatted or used since. Unreadable spots don't change that.
            return False, (f"The drive in {letter}: doesn't hold this test's data any more, so nothing was "
                           "changed. It may be a different drive, or the drive was reformatted or used since. "
                           "If so, choose No next time to delete the saved data.")
        if not todo and not unknown:
            nothing_needed = True
        # Spots that can't be read are given their whole saved content back: what they hold can't be
        # checked, and they can't hold anything readable that would be lost.
        todo = sorted(todo + unknown)

        # 2. put those spots back, highest first: on a wrap-around fake they land on lower ones,
        #    which are then fixed last
        refused = unconfirmed = 0
        for k, i in enumerate(reversed(todo)):
            src.seek(i * size)
            src.read(buf, size)
            data = bytes(buf.view)
            if i not in unknown:
                try:
                    vol.read(chk, pos[i], size)
                    data, kept = judge.merge(bytes(chk.view), data, pos[i])
                    foreign += 1 if kept and i not in noisy else 0
                except WinIOError:
                    pass
            st = _put_back(vol, buf, chk, pos[i], data)
            if st == "refused":
                if not vol.alive():
                    return False, "The drive was disconnected while restoring. Insert it and try again."
                refused += 1
            elif st == "unconfirmed":
                unconfirmed += 1
            if progress:
                progress(k + 1, len(todo))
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
    if refused:
        return False, (f"{refused} spot(s) could not be put back. The saved data is kept, so you can try again. "
                       + RESTORE_ADVICE)
    discard_backup(meta)
    msg = "The drive's original data was put back."
    if foreign:
        msg += (f" Parts of {foreign} spot(s) held other data and were left as they are (normal on a fake "
                "drive; otherwise the drive was used after the test).")
    if unconfirmed:
        msg += (f" {unconfirmed} spot(s) don't read back correctly, which usually means the drive is faulty "
                "or fake.")
    return True, msg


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
        unreadable: set[int] = set()
        changed = False           # True once any test write may have reached the card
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

            # 0. can we write at all? Write one sector back with its own content: harmless either way.
            self.phase("Checking the drive can be written to", 0)
            small = AlignedBuffer(SECT)
            try:
                try:
                    vol.read(small, pos[0], SECT)
                except WinIOError as e:
                    self.io_error(e)          # unplugged raises its own error
                    raise RuntimeError(f"The drive could not be read, so it was not tested. ({winio.describe(e)})") from e
                try:
                    vol.write(small, pos[0], SECT)
                except WinIOError as e:
                    self.io_error(e)          # unplugged / write-protected raise their own errors
                    if e.errno == ERROR_ACCESS_DENIED:
                        if winio.removable_writes_denied():
                            raise WritesDeniedByPolicy() from e
                        raise QuickTestBlocked(winio.describe(e)) from e
                    raise RuntimeError("The drive refused a test write, so it was not tested. Nothing on it was "
                                       f"changed. The drive may be faulty or locked. ({winio.describe(e)})") from e
            finally:
                small.free()

            # 1. save the original contents of every spot (kept on this PC until restored)
            self.phase("Saving the drive's original data", self.n * self.size)
            t0 = time.time()
            noisy: list[int] = []
            again = AlignedBuffer(SECT)
            saved = hashlib.sha256()                 # of the data as it came off the card
            try:
                try:
                    with open(bin_path, "wb") as f:
                        for i, p in enumerate(pos):
                            self.check_cancel()
                            try:
                                vol.read(buf, p, self.size)
                                # A fake's missing memory often returns different noise on every read.
                                vol.read(again, p, SECT)
                                if bytes(again.view) != bytes(buf.view[:SECT]):
                                    noisy.append(i)
                            except WinIOError as e:
                                self.io_error(e)
                                unreadable.add(i)        # never written to, never restored
                                buf.view[:] = bytes(self.size)
                            saved.update(buf.view)
                            f.write(buf.view)
                            self.progress((i + 1) * self.size, self.n * self.size, t0)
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

            # 2. write the test pattern everywhere first, so wrap-around shows up
            pat = Pattern(self.run_id, self.size)
            self.phase("Writing test data", self.n * self.size)
            t0 = time.time()
            written = 0
            write_failed: set[int] = set()
            for i, p in enumerate(pos):
                if self.cancel.is_set():
                    res.cancelled = True
                    break
                if i in unreadable:
                    continue
                pat.fill(buf, p, self.size)
                changed = True
                try:
                    vol.write(buf, p, self.size)
                except WinIOError as e:
                    self.io_error(e)
                    if e.errno == ERROR_ACCESS_DENIED:
                        # Blocked (security software), not a fault of the card: no verdict.
                        raise WritesBlockedMidway() from e
                    res.write_errors += 1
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

            # 3. read every spot back
            if not res.cancelled:
                self.phase("Checking test data", self.n * self.size)
                t0 = time.time()
                good_t, good_n = 0.0, 0
                all_sectors = self.size // SECT
                for i, p in enumerate(pos):
                    if self.cancel.is_set():
                        res.cancelled = True
                        break
                    tc = time.time()
                    if i in unreadable:
                        res.read_errors += 1
                        res.garbage_sectors += all_sectors
                        bad = all_sectors
                    else:
                        try:
                            vol.read(buf, p, self.size)
                            pat.fill(exp, p, self.size)
                            got = bytes(buf.view)
                            bad = pat.compare(got, bytes(exp.view), p, res)
                            if bad and i not in write_failed:   # a refused write isn't an ignored one
                                backup.seek(i * self.size)
                                backup.read(exp, self.size)
                                original = bytes(exp.view)
                                pat.fill(exp, p, self.size)
                                self._count_unchanged(got, original, bytes(exp.view))
                        except WinIOError as e:
                            self.io_error(e)
                            res.read_errors += 1
                            res.garbage_sectors += all_sectors
                            bad = all_sectors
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
                # Every spot still holds exactly what it held before the test: writes are being ignored.
                bad_sectors = res.bad_bytes // SECT
                if res.checked_samples and not good_n and bad_sectors and \
                        res.unchanged_sectors >= 0.9 * bad_sectors:
                    res.writes_ignored = True
                res.read_speed = res.tested_bytes / res.read_seconds if res.read_seconds else 0
                res.read_speed_good = good_n / good_t if good_t else 0

            # 4. look for wrap-around: data written high up that lands lower down
            if not res.cancelled:
                self._probe_wraparound(pos, unreadable, pat)
        finally:
            restored = not changed
            if changed:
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
                res.notes.insert(0, "Some of the drive's original data could not be put back. It is saved on "
                                    "this PC, and the app offers to put it back (also the next time it starts). "
                                    "Don't use the drive until then.")
            res.unreadable_samples = len(unreadable)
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
        found = Counter()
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
                if j % 64 == 0:
                    self.progress((j + 1) * SECT, len(probes) * SECT, t0)
        finally:
            small.free()

        everything = pat.aliases + found
        res.alias_distances = [[d, n] for d, n in everything.most_common(10)]
        period = min((d for d in found if d > 0), default=None) or alias_period(pat.aliases)
        if not period:
            return
        res.alias_period = period
        res.aliased_sectors += sum(found.values())
        # Spots at or above the real capacity only "worked" by overwriting real storage.
        for i, y in enumerate(pos):
            if y + self.size > period and res.cells[i] == "good":
                self._mark(i, "bad")
                res.bad_bytes += self.size

    def _restore(self, vol, pos, backup, buf, chk, unreadable) -> bool:
        """Put every spot's original data back. Returns False if the saved data must be kept: a
        spot's write was refused, or a working spot still holds test data after retrying (so a
        later restore can still fix it). A working spot that holds neither its data nor test data
        afterwards can't store data: it is counted as faulty, and saving its data wouldn't help."""
        res = self.res
        res.restore_problems = 0
        refused = keep = lost = unchecked = 0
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
        # Highest spots first: on a wrap-around fake they land on lower ones, which are then fixed last.
        for k, i in enumerate(reversed(range(len(pos)))):
            if i in unreadable:
                continue
            st = _put_back(vol, buf, chk, pos[i], data[i])
            if st == "refused":
                if not vol.alive():
                    raise DeviceDisconnected()
                refused += 1
            elif st == "unconfirmed" and res.cells[i] in ("good", "written"):   # must hold it again
                for _ in range(2):
                    st = _put_back(vol, buf, chk, pos[i], data[i])
                    if st == "ok":
                        break
                if st != "ok":
                    res.restore_problems += 1
                    try:
                        vol.read(chk, pos[i], self.size)
                        state = judge.state(bytes(chk.view), data[i], pos[i])
                    except WinIOError:
                        state = "ours"                # can't tell: keep the saved data to be safe
                    if state == "ours":
                        keep += 1
                    elif res.cells[i] == "good":
                        lost += 1
                        self._mark(i, "bad")
                        res.bad_bytes += self.size
                    else:
                        unchecked += 1
            self.progress((k + 1) * self.size, len(pos) * self.size, t0)
        if refused:
            res.notes.append(f"{refused} spot(s) could not be written back.")
        if keep:
            res.notes.append(f"{keep} working spot(s) still held test data after restoring.")
        if lost:
            res.notes.append(f"{lost} spot(s) that passed the test could not store their original data again "
                             "afterwards, so the drive is faulty there.")
        if unchecked:
            res.notes.append(f"{unchecked} spot(s) that were not checked before the test stopped could not store "
                             "their original data again, which suggests a fault there.")
        return refused == 0 and keep == 0
