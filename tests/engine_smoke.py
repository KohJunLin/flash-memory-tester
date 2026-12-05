"""Runs both tests against simulated cards, so the engine and verdict logic can be checked
without real hardware or administrator rights. Usage:
    python -m tests.engine_smoke <empty work folder>

Full test: the "card" is a folder on the local disk, and a wrapper around the file handle
makes it behave like a fake card (drops data, wraps around, disconnects, ...).
Quick test: the locked volume is replaced by an in-memory device with the same behaviours,
and every scenario also checks that the card's original data was put back."""
import dataclasses
import os
import shutil
import struct
import sys
import threading

from flashtester import engine, report, winio
from flashtester.winio import WinIOError

MiB, GiB = 2**20, 2**30
FAILS = []


def check(name, cond, detail=""):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}" + (f"  ({detail})" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


# =================================================================== full test
FULL_TOTAL = 384 * MiB


def make_sim_drive(folder, total):
    class SimDrive(winio.DriveInfo):
        @property
        def root(self):
            return folder
    return SimDrive(letter="Z", label="SIM", filesystem="exFAT", total=total + 4 * MiB, free=total + 4 * MiB,
                    disk_size=total + 8 * MiB, partition_length=total + 4 * MiB, vendor="Simulated",
                    product="Card", serial="SIM")


def run_full(folder, behaviour, cancel_at=None, **kw):
    """behaviour: healthy | discard | wrap | disconnect | unopenable"""
    shutil.rmtree(folder, ignore_errors=True)
    os.makedirs(folder)
    sim = make_sim_drive(folder, FULL_TOTAL)
    gone = {"v": False}
    engine.winio.get_drive_info = lambda letter: None if gone["v"] else sim
    engine.winio.device_present = lambda letter: not gone["v"]
    engine.FILE_SIZE = 64 * MiB
    real_handle = winio.Handle
    state = {}

    class FakeHandle(real_handle):
        def __init__(self, path, write, create=False, share=0):
            idx = int(os.path.basename(path)[:4])
            if behaviour == "unopenable" and not write and idx == 2:
                raise WinIOError(2, "The system cannot find the file specified")
            super().__init__(path, write, create, share)
            self.base, self.pos = idx * engine.FILE_SIZE, 0

        def read(self, buf, n):
            x = self.base + self.pos
            if behaviour == "disconnect" and x >= 200 * MiB:
                gone["v"] = True
                raise WinIOError(1117, "The request could not be performed because of an I/O device error")
            super().read(buf, n)
            if behaviour == "discard" and x >= kw["capacity"]:
                buf.view[:n] = os.urandom(n)            # past the real capacity: junk
            if behaviour == "wrap":
                c = kw["capacity"]                      # logical x reads physical x mod c, which holds
                y = x + (FULL_TOTAL - 4 * MiB - x - 1) // c * c   # the last write that landed there
                state["pat"].fill(buf, y, n)
            self.pos += n

        def seek(self, offset):
            super().seek(offset)
            self.pos = offset

    engine.Handle = FakeHandle
    cancel = threading.Event()

    def emit(kind, **d):
        if cancel_at and kind == "progress" and d["done"] >= cancel_at:
            cancel.set()
    t = engine.FullTest(sim, emit, cancel)
    state["pat"] = engine.Pattern(t.run_id, engine.FULL_CHUNK)
    try:
        r = t.run()
    finally:
        engine.Handle = real_handle
    a = report.analyse(r.to_dict(), 32)
    left = os.listdir(folder)
    return r, a, left


def full_suite(base):
    print("Full test")
    r, a, left = run_full(os.path.join(base, "f-healthy"), "healthy")
    check("healthy card passes", a["kind"] == "pass" and r.bad_bytes == 0, a["kind"])
    check("test files removed", left == [], left)

    r, a, _ = run_full(os.path.join(base, "f-discard"), "discard", capacity=192 * MiB)
    check("fake (discards data) detected", a["kind"] == "fake", a["kind"])
    check("real capacity = 192 MiB", a.get("usable") == 192 * MiB, a.get("usable"))

    r, a, _ = run_full(os.path.join(base, "f-wrap"), "wrap", capacity=128 * MiB)
    check("fake (wraps around) detected", a["kind"] == "fake" and a["wrap"], f"{a['kind']} wrap={a.get('wrap')}")
    check("real capacity measured from wrap = 128 MiB", r.alias_period == 128 * MiB, r.alias_period)

    r, a, _ = run_full(os.path.join(base, "f-disconnect"), "disconnect")
    check("disconnect gives 'incomplete', not 'fake'", a["kind"] == "incomplete" and r.disconnected, a["kind"])
    check("nothing counted as bad before the disconnect", r.bad_bytes == 0, r.bad_bytes)
    check("checked part counted (200 MiB)", r.tested_bytes == 200 * MiB, r.tested_bytes)

    r, a, _ = run_full(os.path.join(base, "f-unopenable"), "unopenable")
    check("unopenable file counted bad, test continues", r.completed and r.bad_bytes == 64 * MiB,
          f"completed={r.completed} bad={r.bad_bytes} err={r.fatal_error}")

    r, a, left = run_full(os.path.join(base, "f-cancel"), "healthy", cancel_at=100 * MiB)
    check("cancel while writing: nothing checked", a["kind"] == "incomplete" and a["nothing_checked"],
          f"{a['kind']} tested={r.tested_bytes}")
    check("test files removed after cancel", left == [], left)
    report.build_html(r.to_dict())                     # must render without errors


# =================================================================== quick test
class SimVolume:
    """In-memory card. phys() decides where a logical address really goes."""

    def __init__(self, length, behaviour="healthy", capacity=None, unreadable=(), write_protect=False):
        self.length, self.behaviour, self.capacity = length, behaviour, capacity
        self.unreadable, self.write_protect = unreadable, write_protect
        self.store = {}              # physical sector -> bytes
        self.gone = False
        self.disconnect_after_reads = None
        self.reads = 0

    @staticmethod
    def original(phys_sector):
        return struct.pack("<QQ", 0xC0FFEE, phys_sector) * 256

    def phys(self, sector):
        if self.behaviour == "wrap":
            return sector % (self.capacity // 4096)
        return sector

    def beyond(self, sector):
        return self.behaviour == "discard" and sector * 4096 >= self.capacity

    def read(self, buf, pos, n):
        if self.gone:
            raise WinIOError(1167, "The device is not connected")
        self.reads += 1
        if self.disconnect_after_reads and self.reads > self.disconnect_after_reads:
            self.gone = True
            raise WinIOError(1167, "The device is not connected")
        out = bytearray()
        for s in range(pos // 4096, (pos + n) // 4096):
            if any(lo <= s * 4096 < hi for lo, hi in self.unreadable):
                raise WinIOError(1117, "The request could not be performed because of an I/O device error")
            if self.beyond(s):
                out += os.urandom(4096)
            else:
                p = self.phys(s)
                out += self.store.get(p) or self.original(p)
        buf.view[:n] = bytes(out)

    def write(self, buf, pos, n):
        if self.gone:
            raise WinIOError(1167, "The device is not connected")
        if self.write_protect:
            raise WinIOError(19, "The media is write protected")
        data = bytes(buf.view[:n])
        for k, s in enumerate(range(pos // 4096, (pos + n) // 4096)):
            if not self.beyond(s):
                self.store[self.phys(s)] = data[k * 4096:(k + 1) * 4096]

    def alive(self):
        return not self.gone

    def close(self):
        pass

    def damaged_sectors(self):
        return [p for p, v in self.store.items() if v != self.original(p)]


def run_quick(base, dev, cancel_phase=None):
    folder = os.path.join(base, "appdata")
    shutil.rmtree(folder, ignore_errors=True)
    os.makedirs(folder)
    engine.winio.app_data_folder = lambda: folder
    engine.winio.is_admin = lambda: True
    engine.winio.device_present = lambda letter: not dev.gone
    engine._LockedVolume = lambda letter: dev
    engine.QUICK_SAMPLE_SIZE = 64 * 1024
    drive = winio.DriveInfo(letter="Z", label="SIM", filesystem="exFAT", total=dev.length, free=dev.length,
                            disk_size=dev.length + MiB, partition_length=dev.length, serial="SIM")
    engine.winio.get_drive_info = lambda letter: None if dev.gone else drive
    cancel = threading.Event()

    def emit(kind, **d):
        if cancel_phase and kind == "phase" and d["name"].startswith(cancel_phase):
            cancel.set()
    r = engine.QuickTest(drive, emit, cancel).run()
    a = report.analyse(r.to_dict(), 8)
    report.build_html(r.to_dict(), "Sim", 8)          # must render without errors
    return r, a, engine.pending_backups()


def quick_suite(base):
    print("Quick test")
    L = 8 * GiB
    dev = SimVolume(L)
    r, a, pend = run_quick(base, dev)
    check("healthy card passes", a["kind"] == "pass", f"{a['kind']} err={r.fatal_error}")
    check("original data restored", not dev.damaged_sectors(), len(dev.damaged_sectors()))
    check("no backup left behind", pend == [], len(pend))

    dev = SimVolume(L, "discard", capacity=3 * GiB)
    r, a, pend = run_quick(base, dev)
    check("fake (discards data) detected", a["kind"] == "fake", a["kind"])
    check("capacity estimate within 40 MB of 3 GiB", abs((a.get("usable") or 0) - 3 * GiB) < 40e6, a.get("usable"))
    check("real area restored", not dev.damaged_sectors(), len(dev.damaged_sectors()))

    dev = SimVolume(L, "wrap", capacity=2 * GiB)
    r, a, pend = run_quick(base, dev)
    check("fake (wraps around) detected", a["kind"] == "fake" and a["wrap"], f"{a['kind']} period={r.alias_period}")
    check("real capacity measured = 2 GiB", r.alias_period == 2 * GiB, r.alias_period)
    check("original data restored after wrap-around", not dev.damaged_sectors(), len(dev.damaged_sectors()))

    spots = [(int(f * L), int(f * L) + 40 * MiB) for f in (0.30, 0.55, 0.80)]   # wider than the 32 MiB spot spacing
    dev = SimVolume(L, unreadable=spots)
    r, a, pend = run_quick(base, dev)
    check("unreadable spots: faulty, not a crash", a["kind"] == "faulty" and r.fatal_error is None,
          f"{a['kind']} err={r.fatal_error}")
    check("unreadable spots counted", r.unreadable_samples >= 3, r.unreadable_samples)
    check("data restored around unreadable spots", not dev.damaged_sectors(), len(dev.damaged_sectors()))

    dev = SimVolume(L, write_protect=True)
    r, a, pend = run_quick(base, dev)
    check("write-protected: clear message", r.fatal_error and "write-protected" in r.fatal_error, r.fatal_error)
    check("write-protected: no backup left behind", pend == [], len(pend))

    dev = SimVolume(L)
    dev.disconnect_after_reads = 256 + 100            # during the check phase
    r, a, pend = run_quick(base, dev)
    check("disconnect gives 'incomplete'", a["kind"] == "incomplete" and r.disconnected, a["kind"])
    check("backup kept for later restore", len(pend) == 1, len(pend))
    if pend:
        dev.gone, dev.disconnect_after_reads = False, None        # card plugged back in
        ok, msg = engine.restore_backup(pend[0])
        check("restore after reconnecting works", ok and not dev.damaged_sectors(), msg)
        check("backup removed after restore", engine.pending_backups() == [])

    dev = SimVolume(L)
    r, a, pend = run_quick(base, dev, cancel_phase="Writing")
    check("cancel before checking: nothing checked", a["kind"] == "incomplete" and a["nothing_checked"],
          f"{a['kind']} tested={r.tested_bytes}")
    check("cancel: data restored, no backup left", not dev.damaged_sectors() and pend == [])


# =================================================================== report-only cases
def report_suite():
    print("Report")
    base = dict(mode="full", started="2026-12-05T10:00:00", finished="2026-12-05T11:00:00", completed=True,
                cancelled=False, disconnected=False, fatal_error=None, tested_bytes=1 * GiB, good_bytes=GiB,
                bad_bytes=0, first_bad_offset=None, last_good_before_bad=None, aliased_sectors=0, garbage_sectors=0,
                alias_distances=[], alias_period=None, write_errors=0, read_errors=0, write_speed=1e7,
                read_speed=2e7, read_speed_good=2e7, write_seconds=100, read_seconds=50, samples=0, sample_size=0,
                checked_samples=0, bad_samples=0, unreadable_samples=0, restore_problems=0,
                cells=["good"] * 128, notes=[])
    pi_card = dict(letter="Z", total=268_435_456, disk_size=32_000_000_000, partition_length=268_435_456)
    a = report.analyse(dict(base, drive=pi_card), None)
    check("partly covered card can't fully pass", a["kind"] == "partial_pass", a["kind"])
    report.build_html(dict(base, drive=pi_card))
    whole = dict(letter="Z", total=31_900_000_000, disk_size=31_914_983_424, partition_length=31_910_000_000)
    check("whole card still passes", report.analyse(dict(base, drive=whole), None)["kind"] == "pass")


if __name__ == "__main__":
    work = sys.argv[1]
    os.makedirs(work, exist_ok=True)
    originals = {k: getattr(winio, k) for k in ("get_drive_info", "device_present", "is_admin", "app_data_folder")}
    try:
        full_suite(work)
        for k, v in originals.items():
            setattr(winio, k, v)
        quick_suite(work)
        report_suite()
    finally:
        for k, v in originals.items():
            setattr(winio, k, v)
    print("\nALL PASSED" if not FAILS else f"\n{len(FAILS)} FAILED: {FAILS}")
    sys.exit(1 if FAILS else 0)
