"""Test engine. Two modes:

* FullTest  - fills all free space with files of stamped data, then reads every
              byte back (h2testw/f3 style). Exact, safe for existing files, slow.
* QuickTest - as the signed-in user, locks the volume and tests ~256 spots
              spread over the whole card, saving and restoring the original data
              at each spot (ValiDrive style), plus a wrap-around probe. Fast, approximate.

Every 4 KiB sector of test data starts with MAGIC + run id + its own absolute
position. When a sector reads back wrong, its stamp tells us whether the data was
never stored (no valid stamp) or belongs somewhere else (wrap-around). For
wrap-around the distance between the two positions is a multiple of the card's
real capacity, which is how that capacity is measured.

Events are delivered through a callback so the GUI can run the test in a thread.
"""
from __future__ import annotations

import json
import os
import random
import re
import shutil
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

Event = Callable[..., None]


class Cancelled(Exception):
    pass


class DeviceDisconnected(RuntimeError):
    def __init__(self):
        super().__init__("The card was disconnected during the test, or the card reader stopped responding.")


class WriteProtected(RuntimeError):
    def __init__(self):
        super().__init__("The card is write-protected. If it is an SD card, slide the small lock switch on its "
                         "side towards the metal contacts, then insert it again.")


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
    planned_bytes: int = 0                     # bytes the test set out to cover (the map's full width)
    existing_bytes: int = 0                    # full mode: space already used by files when the test began
    writes_ignored: bool = False               # the card returned unchanged content after being written
    unchanged_sectors: int = 0                 # failed sectors that still held their pre-test content
    tested_bytes: int = 0                      # bytes actually read back and checked
    good_bytes: int = 0
    bad_bytes: int = 0
    first_bad_offset: int | None = None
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
            self.res.fatal_error = str(e)
        except Exception as e:  # noqa: BLE001 - surfaced to the user
            self.res.fatal_error = str(e)
        finally:
            self.res.finished = datetime.now().isoformat(timespec="seconds")
            self.res.good_bytes = max(self.res.tested_bytes - self.res.bad_bytes, 0)
        return self.res

    def _run(self):
        raise NotImplementedError


# ------------------------------------------------------------------ full test
def wipe_drive(drive: winio.DriveInfo, log: Event | None = None) -> None:
    """Delete everything at the root of the card except System Volume Information."""
    root = drive.root
    for name in os.listdir(root):
        if name.lower() == "system volume information":
            continue
        p = os.path.join(root, name)
        if os.path.isdir(p) and not os.path.islink(p):
            shutil.rmtree(p, onerror=_force_remove)
        else:
            _force_remove(os.remove, p, None)
    if log:
        log("log", text="Deleted existing files on the card.")


def _force_remove(func, path, _exc):
    try:
        os.chmod(path, 0o666)
    except OSError:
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
        try:
            try:
                if self.wipe_first:
                    # The card may have been swapped, or the letter reused, since the user confirmed.
                    now = winio.get_drive_info(self.drive.letter)
                    if now is None:
                        raise DeviceDisconnected()
                    if not self.drive.same_card(now) or not winio.is_testable_removable(self.drive.letter):
                        raise RuntimeError(f"Drive {self.drive.letter}: is no longer the card you confirmed, so "
                                           "nothing was deleted. Check the card and start the test again.")
                    self.phase("Deleting existing files", 0)
                    wipe_drive(self.drive, self.emit)
                if os.path.isdir(self.dir):
                    shutil.rmtree(self.dir, onerror=_force_remove)
                os.makedirs(self.dir, exist_ok=True)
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
                raise RuntimeError("The card has no free space to test. Delete its files, or tick "
                                   "'Delete all files on the card first'.")
            res.planned_bytes = total
            res.cells = ["untested"] * MAP_CELLS
            self.cell_size = total / MAP_CELLS
            self.emit("cells", cells=list(res.cells))

            if self._writes_ignored():
                return
            files = self._write(total)
            self._verify(files)
        finally:
            self.emit("phase", name="Removing test files", total=0)
            for _ in range(3):
                try:
                    if os.path.isdir(self.dir):
                        shutil.rmtree(self.dir, onerror=_force_remove)
                    break
                except OSError:
                    if not self.device_alive():
                        break
                    time.sleep(1)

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
        self.phase("Checking the card saves data", 0)
        reads = []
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
        sectors = PROBE_SIZE // SECT
        res.writes_ignored = True
        res.unchanged_sectors = sectors
        res.tested_bytes = res.bad_bytes = PROBE_SIZE
        res.garbage_sectors = sectors
        res.first_bad_offset = 0
        res.cells[0] = "bad"
        self.emit("cell", index=0, status="bad")
        return True

    def _write(self, total: int):
        res = self.res
        pat = Pattern(self.run_id, FULL_CHUNK)
        buf = AlignedBuffer(FULL_CHUNK)
        files, off, idx = [], 0, 0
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
                    res.notes.append(f"A test file could not be created at {winio.fmt_gb(off)}: {e}")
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
                                res.notes.append(f"The card ran out of space after {winio.fmt_gb(off + pos)}.")
                            else:
                                self.io_error(e)
                                res.write_errors += 1
                                res.notes.append(f"Write error at {winio.fmt_gb(off + pos)}: {e}")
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
        exp = AlignedBuffer(FULL_CHUNK)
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


# ------------------------------------------------------------------ quick test
# Runs as the signed-in user: Windows lets the user lock a removable volume and read/write it
# directly through its drive letter (\\.\X:). No administrator rights are involved, so nothing
# here crosses a privilege boundary. Security software (e.g. Acronis Active Protection) may
# still refuse the raw writes; a write check before the test catches that with nothing changed.
QUICK_SAMPLES = 256
QUICK_SAMPLE_SIZE = 1024 * 1024
BOOT_BYTES = 512                 # the volume's first sector: never touched by the test, used as its fingerprint
BACKUP_PREFIX = "quick-backup-"


class QuickTestBlocked(RuntimeError):
    def __init__(self, detail: str):
        super().__init__("Windows did not let this app write to the card directly, which the quick test needs. "
                         "This is usually security software that blocks direct disk writes (for example Acronis "
                         "Active Protection); allowing FlashMemoryTester.exe in it fixes this. Nothing on the card "
                         f"was changed. You can use the full test instead. ({detail})")


def _backup_paths(run_id: int):
    base = os.path.join(winio.app_data_folder(), f"{BACKUP_PREFIX}{run_id:016x}")
    return base + ".bin", base + ".json"


def _sha256_file(path: str) -> str:
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(4 * 2**20), b""):
            h.update(chunk)
    return h.hexdigest()


def _write_json_atomic(path: str, data: dict) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _valid_meta(meta: dict) -> bool:
    """Structural checks on a backup's details, so a damaged or edited file can't direct writes
    to odd places. Where it may write is checked again against the card itself before restoring."""
    try:
        size, length, pos = meta["sample_size"], meta["length"], meta["positions"]
        skip = meta.get("skip", [])
        return (size == QUICK_SAMPLE_SIZE and isinstance(length, int) and length > 0
                and isinstance(meta["letter"], str) and len(meta["letter"]) == 1 and meta["letter"].isalpha()
                and isinstance(meta["boot_sha256"], str) and len(meta["boot_sha256"]) == 64
                and isinstance(meta["bin_sha256"], str) and len(meta["bin_sha256"]) == 64
                and isinstance(pos, list) and 0 < len(pos) <= QUICK_SAMPLES
                and all(isinstance(p, int) and p >= SECT and p % SECT == 0 and p + size <= length for p in pos)
                and all(b - a >= size for a, b in zip(pos, pos[1:]))
                and all(isinstance(i, int) and 0 <= i < len(pos) for i in skip))
    except (KeyError, TypeError):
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
        try:
            with open(os.path.join(folder, name), encoding="utf-8") as f:
                meta = json.load(f)
        except (OSError, ValueError):
            continue
        if not isinstance(meta, dict):
            continue
        meta["_json"] = os.path.join(folder, name)
        meta["_bin"] = os.path.join(folder, stem + ".bin")
        meta["_valid"] = _valid_meta(meta) and os.path.isfile(meta["_bin"]) \
            and os.path.getsize(meta["_bin"]) == len(meta["positions"]) * meta["sample_size"]
        out.append(meta)
    # A data file with no details file is a backup that never finished (killed while saving): the
    # card wasn't written to yet, so it isn't needed.
    for name in names:
        if name.startswith(BACKUP_PREFIX) and name.endswith(".bin") and name[:-4] + ".json" not in names:
            try:
                os.remove(os.path.join(folder, name))
            except OSError:
                pass
    out.sort(key=lambda m: str(m.get("created", "")), reverse=True)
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

    def __init__(self, letter: str):
        self.h = Handle(f"\\\\.\\{letter}:", write=True,
                        share=winio.FILE_SHARE_READ | winio.FILE_SHARE_WRITE)
        try:
            try:
                self.h.ioctl(winio.FSCTL_LOCK_VOLUME)
            except WinIOError:
                # Something has files open on the card: force it to let go.
                self.h.ioctl(winio.FSCTL_DISMOUNT_VOLUME)
                try:
                    self.h.ioctl(winio.FSCTL_LOCK_VOLUME)
                except WinIOError as e:
                    raise RuntimeError("Windows would not give exclusive access to the card. Close any "
                                       "programs or windows using it and try again.") from e
            self.h.ioctl(winio.FSCTL_DISMOUNT_VOLUME)
            try:
                self.h.ioctl(winio.FSCTL_ALLOW_EXTENDED_DASD_IO)
            except WinIOError:
                pass
            self.length, = struct.unpack("<q", self.h.ioctl(winio.IOCTL_DISK_GET_LENGTH_INFO, 8))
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


def _boot_sha256(vol) -> str:
    import hashlib
    b = AlignedBuffer(SECT)
    try:
        vol.read(b, 0, SECT)
        return hashlib.sha256(bytes(b.view[:BOOT_BYTES])).hexdigest()
    finally:
        b.free()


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


def restore_backup(meta: dict) -> tuple[bool, str]:
    """Put a leftover quick-test backup back on its card. The backup is only deleted once every
    spot is confirmed to hold its original data."""
    if not meta.get("_valid"):
        return False, "This saved data is incomplete or damaged, so it can't be put back safely."
    letter = meta["letter"].upper()
    if not winio.is_testable_removable(letter) or letter in winio.app_drive_letters():
        return False, f"Insert the same card as drive {letter}: and try again."
    if _sha256_file(meta["_bin"]) != meta["bin_sha256"]:
        return False, "The saved data has changed since it was saved, so it can't be put back safely."
    info = winio.get_drive_info(letter)          # None if the test left the file system unreadable
    if info is not None and meta.get("serial") and info.serial != meta["serial"]:
        return False, f"The card in {letter}: is not the one that was being tested. Insert that card and try again."
    try:
        vol = _LockedVolume(letter)
    except (WinIOError, RuntimeError) as e:
        return False, f"Could not open the card in {letter}: ({e})."
    size = meta["sample_size"]
    buf, chk = AlignedBuffer(size), AlignedBuffer(size)
    try:
        if vol.length != meta["length"] or _boot_sha256(vol) != meta["boot_sha256"]:
            return False, f"The card in {letter}: is not the one that was being tested. Insert that card and try again."
        skip = set(meta.get("skip", []))
        refused = unconfirmed = 0
        with open(meta["_bin"], "rb") as f:
            data = [f.read(size) for _ in meta["positions"]]
        # Highest spots first: on a wrap-around fake they land on lower ones, which are then fixed last.
        for i in reversed(range(len(meta["positions"]))):
            if i in skip:
                continue
            st = _put_back(vol, buf, chk, meta["positions"][i], data[i])
            if st == "refused":
                if not vol.alive():
                    return False, "The card was disconnected while restoring. Insert it and try again."
                refused += 1
            elif st == "unconfirmed":
                unconfirmed += 1
    finally:
        buf.free()
        chk.free()
        vol.close()
    if refused:
        return False, (f"{refused} spot(s) could not be put back. The saved data is kept, so you can try again "
                       "(for example after allowing the app in your security software).")
    discard_backup(meta)
    if unconfirmed:
        return True, (f"The card's original data was put back, but {unconfirmed} spot(s) don't read it back "
                      "correctly, which usually means the card is faulty or fake.")
    return True, "The card's original data was put back."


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
            raise RuntimeError(f"Drive {self.drive.letter}: is no longer the card you confirmed, so nothing was "
                               "changed. Check the card and start the test again.")
        try:
            vol = self.vol = _LockedVolume(self.drive.letter)
        except WinIOError as e:
            self.io_error(e)
            raise
        bin_path, json_path = _backup_paths(self.run_id)
        buf = exp = backup = None
        pos: list[int] = []
        unreadable: set[int] = set()
        changed = False           # True once any test write may have reached the card
        try:
            buf, exp = AlignedBuffer(self.size), AlignedBuffer(self.size)
            length = vol.length
            pos = quick_positions(length, self.n, self.size)
            if len(pos) < 2:
                raise RuntimeError("This card is too small for the quick test. Use the full test.")
            self.n = res.samples = len(pos)
            res.planned_bytes = self.n * self.size
            res.cells = ["untested"] * self.n
            self.emit("cells", cells=list(res.cells))
            res.drive["partition_length"] = length
            res.drive["sample_positions"] = pos

            # 0. can we write at all? Write one sector back with its own content: harmless either way.
            self.phase("Checking the card can be written to", 0)
            small = AlignedBuffer(SECT)
            try:
                vol.read(small, pos[0], SECT)
                vol.write(small, pos[0], SECT)
            except WinIOError as e:
                self.io_error(e)              # unplugged / write-protected raise their own errors
                raise QuickTestBlocked(str(e)) from e
            finally:
                small.free()
            boot = _boot_sha256(vol)

            # 1. save the original contents of every spot (kept on this PC until restored)
            self.phase("Saving the card's original data", self.n * self.size)
            t0 = time.time()
            with open(bin_path, "wb") as f:
                for i, p in enumerate(pos):
                    self.check_cancel()
                    try:
                        vol.read(buf, p, self.size)
                    except WinIOError as e:
                        self.io_error(e)
                        unreadable.add(i)        # never written to, never restored
                        buf.view[:] = bytes(self.size)
                    f.write(buf.view)
                    self.progress((i + 1) * self.size, self.n * self.size, t0)
                f.flush()
                os.fsync(f.fileno())
            meta = {"letter": self.drive.letter, "serial": self.drive.serial, "length": length,
                    "boot_sha256": boot, "bin_sha256": _sha256_file(bin_path), "positions": pos,
                    "skip": sorted(unreadable), "sample_size": self.size,
                    "created": datetime.now().isoformat(timespec="seconds")}
            _write_json_atomic(json_path, meta)
            backup = open(bin_path, "rb")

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
                raise RuntimeError("The card refused every test write, so it could not be tested. "
                                   + res.notes[-1].replace("First write error: ", "Details: "))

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
                                self._count_unchanged(got, backup.read(self.size), bytes(exp.view))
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
            res.unreadable_samples = len(unreadable)
            if res.cells:
                res.bad_samples = sum(c in ("bad", "partial") for c in res.cells)
                first_bad = next((i for i, c in enumerate(res.cells) if c in ("bad", "partial")), None)
                if first_bad is not None and pos:
                    res.first_bad_offset = pos[first_bad]
                    res.last_good_before_bad = pos[first_bad - 1] + self.size if first_bad > 0 else 0
            if backup:
                backup.close()
            restored = not changed
            if changed:
                # 5. put the original data back (also after errors, cancel or a disconnect)
                try:
                    restored = self._restore(vol, pos, bin_path, buf, exp, unreadable)
                except Exception as e:  # noqa: BLE001
                    res.notes.append(f"Original data could not be put back automatically ({e}).")
            if restored:              # restored, or nothing was ever written: the backup isn't needed
                for p in (bin_path, json_path):
                    try:
                        os.remove(p)
                    except OSError:
                        pass
            else:
                res.notes.append("The card's original data is saved on this PC; the app will offer to put it "
                                 "back the next time it starts.")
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

    def _restore(self, vol, pos, bin_path, buf, chk, unreadable) -> bool:
        """Put every spot's original data back. Returns True unless a spot could not be written
        back and doesn't hold its original data, in which case the backup must be kept."""
        res = self.res
        res.restore_problems = 0
        refused = 0
        self.phase("Restoring the card's original data", len(pos) * self.size)
        t0 = time.time()
        with open(bin_path, "rb") as f:
            data = [f.read(self.size) for _ in pos]
        # Highest spots first: on a wrap-around fake they land on lower ones, which are then fixed last.
        for k, i in enumerate(reversed(range(len(pos)))):
            if i in unreadable:
                continue
            st = _put_back(vol, buf, chk, pos[i], data[i])
            if st == "refused":
                if not vol.alive():
                    raise DeviceDisconnected()
                refused += 1
            if st != "ok" and res.cells[i] == "good":      # a working spot must hold its data again
                res.restore_problems += 1
            self.progress((k + 1) * self.size, len(pos) * self.size, t0)
        if res.restore_problems or refused:
            res.notes.append(f"{max(res.restore_problems, refused)} spot(s) did not hold their original data "
                             "after restoring.")
        return refused == 0
