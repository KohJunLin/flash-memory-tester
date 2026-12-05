"""Test engine. Two modes:

* FullTest  - fills all free space with files of stamped data, then reads every
              byte back (h2testw/f3 style). Exact, safe for existing files, slow.
* QuickTest - with administrator rights, locks the volume and tests ~256 spots
              spread over the whole card, saving and restoring the original data
              at each spot (ValiDrive style). Fast, approximate.

Every 4 KiB sector of test data starts with MAGIC + run id + its own absolute
position, so wrap-around (aliasing) and dropped writes can be told apart.
Events are delivered through a callback so the GUI can run the test in a thread.
"""
from __future__ import annotations

import json
import os
import random
import shutil
import struct
import threading
import time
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
MAP_CELLS = 128

Event = Callable[..., None]


class Cancelled(Exception):
    pass


# ------------------------------------------------------------------ result
@dataclass
class TestResult:
    mode: str                                  # "full" | "quick"
    drive: dict
    started: str = ""
    finished: str = ""
    completed: bool = False
    cancelled: bool = False
    fatal_error: str | None = None
    tested_bytes: int = 0
    good_bytes: int = 0
    bad_bytes: int = 0
    first_bad_offset: int | None = None
    last_good_before_bad: int | None = None    # quick mode: last good sample position below first bad
    aliased_sectors: int = 0
    garbage_sectors: int = 0
    write_errors: int = 0
    read_errors: int = 0
    write_speed: float = 0.0                   # bytes/s
    read_speed: float = 0.0
    read_speed_good: float = 0.0
    write_seconds: float = 0.0
    read_seconds: float = 0.0
    samples: int = 0
    sample_size: int = 0
    bad_samples: int = 0
    restore_problems: int = 0
    cells: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


# ------------------------------------------------------------------ pattern
class Pattern:
    def __init__(self, run_id: int, size: int):
        self.run_id = run_id
        self.size = size
        self.rnd = random.Random(run_id).randbytes(size + 65536)

    def fill(self, buf: AlignedBuffer, abs_pos: int, n: int) -> None:
        r = (abs_pos // SECT * 7919) % 65536
        buf.view[:n] = self.rnd[r:r + n]
        for s in range(0, n, SECT):
            STAMP.pack_into(buf.view, s, MAGIC, self.run_id, abs_pos + s)

    def compare(self, got: bytes, expected: bytes, abs_pos: int, res: TestResult,
                valid_positions: Callable[[int], bool] | None = None) -> int:
        """Count bad sectors in one buffer; classify them as aliased or garbage."""
        if got == expected:
            return 0
        bad = 0
        for s in range(0, len(got), SECT):
            if got[s:s + SECT] == expected[s:s + SECT]:
                continue
            bad += 1
            magic, rid, stamp = STAMP.unpack_from(got, s)
            here = abs_pos + s
            if magic == MAGIC and rid == self.run_id and stamp != here and \
                    (valid_positions is None or valid_positions(stamp)):
                res.aliased_sectors += 1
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

    def run(self) -> TestResult:
        self.res.started = datetime.now().isoformat(timespec="seconds")
        try:
            self._run()
            self.res.completed = not self.res.cancelled
        except Cancelled:
            self.res.cancelled = True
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
            if self.wipe_first:
                self.phase("Deleting existing files", 0)
                wipe_drive(self.drive, self.emit)
            if os.path.isdir(self.dir):
                shutil.rmtree(self.dir, onerror=_force_remove)
            os.makedirs(self.dir, exist_ok=True)

            fresh = winio.get_drive_info(self.drive.letter) or self.drive
            res.drive = asdict(fresh)
            headroom = 64 * 2**20 if fresh.free > 2**30 else 4 * 2**20
            total = fresh.free - headroom
            total -= total % FULL_CHUNK
            if total <= 0:
                raise RuntimeError("The card has no free space to test. Delete its files, or tick "
                                   "'Delete existing files on the card first'.")
            res.cells = ["untested"] * MAP_CELLS
            self.cell_size = total / MAP_CELLS
            self.emit("cells", cells=list(res.cells))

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
                    time.sleep(1)

    def _cell(self, pos: int) -> int:
        return min(int(pos / self.cell_size), MAP_CELLS - 1)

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
                h = Handle(path, write=True, create=True)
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
        res.tested_bytes = off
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
        try:
            for path, foff, fsize in files:
                h = Handle(path, write=False)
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
                        except WinIOError:
                            res.read_errors += 1
                            bad = FULL_CHUNK // SECT
                            res.garbage_sectors += bad
                            if res.first_bad_offset is None or abs_pos < res.first_bad_offset:
                                res.first_bad_offset = abs_pos
                            h.seek(pos + FULL_CHUNK)
                        dt = time.time() - tc
                        if bad == 0:
                            good_time += dt
                            good_bytes += FULL_CHUNK
                        res.bad_bytes += bad * SECT
                        account(abs_pos, bad, final=(done + FULL_CHUNK >= total))
                        pos += FULL_CHUNK
                        done += FULL_CHUNK
                        self.progress(done, total, t0)
                finally:
                    h.close()
        finally:
            buf.free()
            exp.free()
            res.read_seconds = time.time() - t0
            res.read_speed = done / res.read_seconds if res.read_seconds else 0
            res.read_speed_good = good_bytes / good_time if good_time else 0
            if done < total:      # cancelled part-way: only count what was checked
                res.tested_bytes = done


# ------------------------------------------------------------------ quick test
QUICK_SAMPLES = 256
QUICK_SAMPLE_SIZE = 1024 * 1024


def _backup_paths(run_id: int):
    base = os.path.join(winio.app_data_folder(), f"quick-backup-{run_id:x}")
    return base + ".bin", base + ".json"


def pending_backups() -> list[dict]:
    """Backups left behind by an interrupted quick test (e.g. power cut)."""
    out = []
    folder = winio.app_data_folder()
    for name in os.listdir(folder):
        if name.startswith("quick-backup-") and name.endswith(".json"):
            try:
                with open(os.path.join(folder, name), encoding="utf-8") as f:
                    meta = json.load(f)
                meta["_json"] = os.path.join(folder, name)
                out.append(meta)
            except (OSError, ValueError):
                pass
    return out


def discard_backup(meta: dict) -> None:
    for p in (meta.get("bin"), meta.get("_json")):
        try:
            if p:
                os.remove(p)
        except OSError:
            pass


class _LockedVolume:
    """Exclusive, unbuffered access to a whole volume (needs administrator)."""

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


def restore_backup(meta: dict) -> tuple[bool, str]:
    """Write a leftover quick-test backup back to its card."""
    info = winio.get_drive_info(meta["letter"])
    if info is None or (meta.get("serial") and info.serial != meta["serial"]) \
            or (meta.get("volume_total") and info.total != meta["volume_total"]):
        return False, f"Insert the same card as drive {meta['letter']}: and try again."
    vol = _LockedVolume(meta["letter"])
    buf = AlignedBuffer(meta["sample_size"])
    try:
        with open(meta["bin"], "rb") as f:
            for pos in meta["positions"]:
                buf.view[:] = f.read(meta["sample_size"])
                vol.write(buf, pos, meta["sample_size"])
    finally:
        buf.free()
        vol.close()
    discard_backup(meta)
    return True, "The card's original data was restored."


class QuickTest(_Base):
    mode = "quick"

    def __init__(self, drive, on_event, cancel, samples: int = QUICK_SAMPLES):
        super().__init__(drive, on_event, cancel)
        self.n = samples
        self.size = QUICK_SAMPLE_SIZE

    def _run(self):
        if not winio.is_admin():
            raise RuntimeError("The quick test needs administrator rights.")
        res = self.res
        res.samples, res.sample_size = self.n, self.size
        vol = _LockedVolume(self.drive.letter)
        bin_path, json_path = _backup_paths(self.run_id)
        buf = AlignedBuffer(self.size)
        exp = AlignedBuffer(self.size)
        restore_needed = False
        try:
            length = vol.length
            start = min(2**20, length // 64)
            last = (length - self.size) // SECT * SECT
            span = last - start
            pos = sorted({start + (span * i // (self.n - 1)) // SECT * SECT for i in range(self.n)})
            self.n = res.samples = len(pos)
            pos_set = set(pos)
            res.cells = ["untested"] * self.n
            self.emit("cells", cells=list(res.cells))
            res.tested_bytes = self.n * self.size
            res.drive["partition_length"] = length

            # 1. save the original contents of every spot (kept on this PC until restored)
            meta = {"letter": self.drive.letter, "serial": self.drive.serial, "volume_total": self.drive.total,
                    "positions": pos, "sample_size": self.size, "bin": bin_path,
                    "created": datetime.now().isoformat(timespec="seconds")}
            self.phase("Saving the card's original data", self.n * self.size)
            t0 = time.time()
            with open(bin_path, "wb") as f:
                for i, p in enumerate(pos):
                    self.check_cancel()
                    vol.read(buf, p, self.size)
                    f.write(buf.view)
                    self.progress((i + 1) * self.size, self.n * self.size, t0)
                f.flush()
                os.fsync(f.fileno())
            with open(json_path, "w", encoding="utf-8") as f:
                json.dump(meta, f)

            # 2. write the test pattern everywhere first, so wrap-around shows up
            pat = Pattern(self.run_id, self.size)
            restore_needed = True
            self.phase("Writing test data", self.n * self.size)
            t0 = time.time()
            written = 0
            write_failed = set()
            for i, p in enumerate(pos):
                if self.cancel.is_set():
                    res.cancelled = True
                    break
                pat.fill(buf, p, self.size)
                try:
                    vol.write(buf, p, self.size)
                except WinIOError:
                    res.write_errors += 1
                    write_failed.add(i)
                written += self.size
                res.cells[i] = "written"
                self.emit("cell", index=i, status="written")
                self.progress(written, self.n * self.size, t0)
            res.write_seconds = time.time() - t0
            res.write_speed = written / res.write_seconds if res.write_seconds else 0

            # 3. read every spot back
            if not res.cancelled:
                self.phase("Checking test data", self.n * self.size)
                t0 = time.time()
                good_t, good_n = 0.0, 0
                first_bad_idx = None
                for i, p in enumerate(pos):
                    if self.cancel.is_set():
                        res.cancelled = True
                        break
                    tc = time.time()
                    try:
                        vol.read(buf, p, self.size)
                        pat.fill(exp, p, self.size)
                        bad = pat.compare(bytes(buf.view), bytes(exp.view), p, res, pos_set.__contains__)
                    except WinIOError:
                        res.read_errors += 1
                        bad = self.size // SECT
                        res.garbage_sectors += bad
                        if res.first_bad_offset is None or p < res.first_bad_offset:
                            res.first_bad_offset = p
                    if i in write_failed and bad == 0:
                        bad = self.size // SECT
                    if bad == 0:
                        good_t += time.time() - tc
                        good_n += self.size
                        st = "good"
                    else:
                        res.bad_samples += 1
                        res.bad_bytes += bad * SECT
                        st = "bad" if bad >= (self.size // SECT) * 0.98 else "partial"
                        if first_bad_idx is None:
                            first_bad_idx = i
                    res.cells[i] = st
                    self.emit("cell", index=i, status=st)
                    self.progress((i + 1) * self.size, self.n * self.size, t0)
                res.read_seconds = time.time() - t0
                res.read_speed = (self.n * self.size) / res.read_seconds if res.read_seconds else 0
                res.read_speed_good = good_n / good_t if good_t else 0
                if first_bad_idx is not None:
                    res.first_bad_offset = pos[first_bad_idx]
                    res.last_good_before_bad = pos[first_bad_idx - 1] + self.size if first_bad_idx > 0 else 0
                res.drive["sample_positions"] = pos

            # 4. put the original data back
            self._restore(vol, pos, bin_path, buf, exp, res.cells)
            restore_needed = False
            for p in (bin_path, json_path):
                try:
                    os.remove(p)
                except OSError:
                    pass
        finally:
            if restore_needed:
                try:
                    self._restore(vol, pos, bin_path, buf, exp, res.cells)
                    for p in (bin_path, json_path):
                        os.remove(p)
                except Exception as e:  # noqa: BLE001
                    res.notes.append(f"Original data could not be put back automatically ({e}). "
                                     "It is saved on this PC and the app will offer to restore it next time.")
            buf.free()
            exp.free()
            vol.close()

    def _restore(self, vol, pos, bin_path, buf, exp, cells):
        res = self.res
        self.phase("Restoring the card's original data", len(pos) * self.size)
        t0 = time.time()
        with open(bin_path, "rb") as f:
            for i, p in enumerate(pos):
                original = f.read(self.size)
                buf.view[:] = original
                vol.write(buf, p, self.size)
                if cells[i] == "good":     # spots that work must hold their original data again
                    vol.read(exp, p, self.size)
                    if bytes(exp.view) != original:
                        res.restore_problems += 1
                self.progress((i + 1) * self.size, len(pos) * self.size, t0)
        if res.restore_problems:
            res.notes.append(f"{res.restore_problems} spot(s) did not read back their original data after restoring.")
