"""Runs both tests against simulated cards, so the engine and verdict logic can be checked
without real hardware. Usage:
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
POLICY_DENIES_WRITES = [False]          # simulated Group Policy for the quick test


def check(name, cond, detail=""):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}" + (f"  ({detail})" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


# =================================================================== full test
FULL_TOTAL = 384 * MiB


def make_sim_drive(folder, total, existing=0):
    class SimDrive(winio.DriveInfo):
        @property
        def root(self):
            return folder
    return SimDrive(letter="Z", label="SIM", filesystem="exFAT", total=total + 4 * MiB + existing,
                    free=total + 4 * MiB, disk_size=total + 8 * MiB + existing,
                    partition_length=total + 4 * MiB + existing, vendor="Simulated", product="Card", serial="SIM")


def old_content(x, n):
    """What a read-only card returns: whatever was stored there before, unaffected by writes."""
    return b"".join(struct.pack("<QQ", 0xDEAD, s) * 256 for s in range(x // 4096, (x + n) // 4096))


def make_junction(link, target):
    import subprocess
    os.makedirs(target, exist_ok=True)
    link, target = os.path.abspath(link), os.path.abspath(target)
    subprocess.run(["cmd", "/c", "mklink", "/J", link, target], check=True, stdout=subprocess.DEVNULL)


def run_full(folder, behaviour, cancel_at=None, existing=0, wipe=False, swap=False, links=(), **kw):
    """behaviour: healthy | discard | wrap | disconnect | unopenable | readonly.
    wipe: tick 'delete all files first'; swap: a different card is in the drive by the time it starts."""
    shutil.rmtree(folder, ignore_errors=True)
    os.makedirs(folder)
    with open(os.path.join(folder, "photo.jpg"), "w") as f:
        f.write("existing file")
    for name, target in links:                  # a hostile card: links pointing at the PC
        make_junction(os.path.join(folder, name), target)
    sim = make_sim_drive(folder, FULL_TOTAL, existing)
    other = dataclasses.replace(sim, volume_serial=sim.volume_serial + 1)
    gone = {"v": False}
    engine.winio.get_drive_info = lambda letter: None if gone["v"] else (other if swap else sim)
    engine.winio.is_testable_removable = lambda letter: True
    engine.winio.device_present = lambda letter: not gone["v"]
    engine.FILE_SIZE = 64 * MiB
    engine.winio.file_place = lambda path, offset=0: existing
    real_handle = winio.Handle
    state = {}

    class FakeHandle(real_handle):
        def __init__(self, path, write, create=False, share=0):
            name = os.path.basename(path)
            idx = int(name[:4]) if name[:4].isdigit() else 0     # probe.dat sits at the start of free space
            if behaviour == "unopenable" and not write and idx == 2:
                raise WinIOError(2, "The system cannot find the file specified")
            super().__init__(path, write, create, share)
            self.base, self.pos = idx * engine.FILE_SIZE, 0
            self.probe = not name[:4].isdigit()

        def read(self, buf, n):
            x = self.base + self.pos
            if behaviour == "disconnect" and x >= 200 * MiB:
                gone["v"] = True
                raise WinIOError(1117, "The request could not be performed because of an I/O device error")
            super().read(buf, n)
            if behaviour == "discard" and x >= kw["capacity"]:
                buf.view[:n] = os.urandom(n)            # past the real capacity: junk
            if behaviour == "readonly":
                buf.view[:n] = old_content(x, n)
            if behaviour == "wrap" and not self.probe:   # the sim models the card after the fill, so the
                c = kw["capacity"]                       # small probe written beforehand reads back fine                      # logical x reads physical x mod c, which holds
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
    t = engine.FullTest(sim, emit, cancel, wipe_first=wipe)
    state["pat"] = engine.Pattern(t.run_id, engine.FULL_CHUNK)
    try:
        r = t.run()
    finally:
        engine.Handle = real_handle
    a = report.analyse(r.to_dict(), 32)
    left = os.listdir(folder)
    return r, a, left


def run_early(base, behaviour, capacity=0, total=8 * GiB, existing=0, cancel_at=None, zone=None, cursor=0,
              in_use=False, glitch=0, files_beyond=False):
    """Full test on a large simulated drive. Only remembers which data each 4 MB piece holds, not the data.
    behaviour: healthy | discard | newest | wrap | zone (a bad patch) | dead (nothing can be read back)
    | dying (fine until 2 GiB is written, then nothing is readable).
    cursor: Windows carries on writing from here, unless the drive can be taken offline first (in_use: it can't)."""
    folder = os.path.join(base, "early")
    shutil.rmtree(folder, ignore_errors=True)
    os.makedirs(folder)
    sim = make_sim_drive(folder, total, existing)
    engine.winio.get_drive_info = lambda letter: sim
    engine.winio.is_testable_removable = lambda letter: True
    engine.winio.device_present = lambda letter: True
    C = engine.FULL_CHUNK
    held, probe = {}, {}                                  # physical piece -> position of the data in it
    top = {"v": 0}
    where, seen = {"v": cursor}, {}

    def lock(letter, write=True):
        if in_use:
            raise engine.CardInUse()
        where["v"] = 0
        return type("V", (), {"close": lambda self: None})()

    def place(x):                                         # position in the test data -> place on the drive
        return (x + where["v"]) % (total - total % C)

    class Dev:
        def __init__(self, path, write, create=False, share=0):
            name = os.path.basename(path)
            self.probe = not name[:4].isdigit()
            self.base, self.pos = 0 if self.probe else int(name[:4]) * engine.FILE_SIZE, 0

        def write(self, buf, n):
            x = self.base + self.pos
            self.pos += n
            if self.probe:
                probe[x] = bytes(buf.view[:n])
                return
            top["v"] = max(top["v"], x + n)
            if behaviour == "discard" and place(x) >= capacity or behaviour == "zone" and zone[0] <= x < zone[1]:
                return
            key = x % capacity if behaviour == "wrap" else x
            held.pop(key, None)
            held[key] = x
            while behaviour == "newest" and len(held) * C > capacity:
                del held[next(iter(held))]

        def read(self, buf, n):
            x = self.base + self.pos
            self.pos += n
            if self.probe:
                lost = behaviour == "discard" and place(x) >= capacity
                buf.view[:n] = bytes(n) if lost else probe[x]
                return
            if glitch and n == engine.CHECK_SIZE:
                seen[x] = seen.get(x, 0) + 1
                if seen[x] % 3 and seen[x] % 3 <= glitch:   # this many failures in a row, then fine
                    raise WinIOError(1117, "The request could not be performed because of an I/O device error")
            if behaviour == "dead" or behaviour == "dying" and top["v"] > 2 * GiB:
                raise WinIOError(1117, "The request could not be performed because of an I/O device error")
            src = held.get(x % capacity if behaviour == "wrap" else x)
            if src is None:
                buf.view[:n] = bytes(n)
            else:
                state["pat"].fill(buf, src, n)

        def seek(self, offset):
            self.pos = offset

        def close(self):
            pass

    names = ("Handle", "FILE_SIZE", "CHECK_FIRST", "STOP_BYTES", "_LockedVolume")
    saved = [getattr(engine, k) for k in names]
    saved_place = winio.file_place
    engine._LockedVolume = lock
    # files_beyond: the existing files are past the real memory, so the test data starts at 0
    winio.file_place = lambda path, offset=0: (Dev(path, False).base + offset + where["v"]
                                               + (0 if files_beyond else existing))
    engine.Handle, engine.FILE_SIZE, engine.CHECK_FIRST, engine.STOP_BYTES = Dev, 128 * MiB, 256 * MiB, 256 * MiB
    cancel, state = threading.Event(), {}

    def emit(kind, **d):
        if cancel_at and kind == "progress" and d["done"] >= cancel_at:
            cancel.set()
    t = engine.FullTest(sim, emit, cancel)
    state["pat"] = engine.Pattern(t.run_id, C)
    try:
        r = t.run()
    finally:
        winio.file_place = saved_place
        for k, v in zip(names, saved):
            setattr(engine, k, v)
    a = report.analyse(r.to_dict(), None)
    html = report.build_html(r.to_dict(), "Sim", 8)
    return r, a, html, top["v"]


def early_suite(base):
    print("Full test: checks while filling")
    G = GiB
    r, a, html, wrote = run_early(base, "healthy")
    check("healthy drive: filled completely, passes", a["label"] == "Passed" and not r.stopped_early and
          wrote == r.planned_bytes == r.tested_bytes, f"{a['label']} {wrote}")
    check("healthy drive: checked along the way, nothing lost", r.checks >= 5 and r.check_lost == 0, r.checks)

    r, a, html, wrote = run_early(base, "discard", capacity=G)
    check("fake (discards data): found early", a["kind"] == "fake" and r.stopped_early and wrote <= 1.6 * G,
          f"{a['label']} {wrote / G:.2f}")
    check("...real capacity still exact", a["usable"] == G, a["usable"])
    check("...not called displaced; report says it stopped early", not r.displaced and "The test stopped early" in html)
    check("...missing capacity is of the whole drive", a["failed"] > 6.9 * G, a["failed"])

    r, a, html, wrote = run_early(base, "discard", capacity=G, existing=2 * G)
    check("fake with files: capacity includes them", a["kind"] == "fake" and a["usable"] == 3 * G, a["usable"])

    r, a, html, wrote = run_early(base, "discard", capacity=G, existing=2 * G, files_beyond=True)
    check("fake with its files beyond the real memory: they aren't counted (seen on a real card)",
          a["kind"] == "fake" and a["usable"] == G, a["usable"])

    r, a, html, wrote = run_early(base, "newest", capacity=G)
    check("fake keeping only the newest data: 'not genuine'", a["kind"] == "fake" and a["displaced"] and
          wrote <= 1.6 * G, f"{a['label']} displaced={r.displaced} {wrote / G:.2f}")
    check("...real capacity measured", a["usable"] == G, a["usable"])
    check("...report explains it", "Older data disappeared" in html and "real storage ends here" not in html)

    r, a, html, wrote = run_early(base, "newest", capacity=100 * MiB)
    check("fake keeping only the newest 100 MB: found early, never a pass", a["kind"] in ("fake", "faulty") and
          (a["kind"] == "fake" or a["maybe_fake"]) and r.stopped_early and wrote <= G, f"{a['label']} {wrote / G:.2f}")

    r, a, html, wrote = run_early(base, "wrap", capacity=G)
    check("wrap-around fake: found early, capacity exact", a["kind"] == "fake" and a["wrap"] and a["usable"] == G and
          wrote <= 1.6 * G, f"{a['label']} {a.get('usable')} {wrote / G:.2f}")

    r, a, html, wrote = run_early(base, "zone", zone=(G // 2, G // 2 + 200 * MiB))
    check("genuine drive with a 200 MB bad patch: filled completely, 'faulty'", a["label"] == "Faulty" and
          not r.stopped_early and wrote == r.planned_bytes and r.check_lost > 0, f"{a['label']} {wrote / G:.2f}")

    r, a, html, wrote = run_early(base, "dead")
    check("nothing readable: stops early, 'faulty', not fake", a["label"] == "Faulty" and r.stopped_early,
          f"{a['label']} {r.stopped_early}")
    r, a, html, wrote = run_early(base, "dying")
    check("drive dies part-way: stops early, 'faulty', not fake", a["label"] == "Faulty" and r.stopped_early
          and not r.displaced and wrote < 3 * G, f"{a['label']} {wrote / G:.2f}")

    r, a, html, wrote = run_early(base, "healthy", cancel_at=2 * G)
    check("cancelled while filling: says what was seen, no verdict", a["kind"] == "incomplete" and r.checks > 0 and
          "a fake can hold that much" in html, a["kind"])
    r, a, html, wrote = run_early(base, "healthy", glitch=1)
    check("single read hiccups during the checks: ignored, passes", a["label"] == "Passed" and r.check_lost == 0,
          f"{a['label']} {r.check_lost}")
    r, a, html, wrote = run_early(base, "healthy", glitch=2)
    check("checks can't read, but the data is fine afterwards: no verdict", a["kind"] == "incomplete" and
          "no clear result" in html, f"{a['label']}")

    # Seen on a real fake: a second test in a row began in the missing part, and was called "not saving data".
    r, a, html, wrote = run_early(base, "discard", capacity=G, cursor=2 * G)
    check("second test in a row: starts from the beginning again, 'not genuine'", a["kind"] == "fake" and
          a["usable"] == G and r.stopped_early, f"{a['label']} {a.get('usable')}")
    r, a, html, wrote = run_early(base, "discard", capacity=G, cursor=2 * G, in_use=True)
    check("...drive in use, so it can't: no early stop, not called 'not saving'", a["kind"] in ("fake", "faulty") and
          (a["kind"] == "fake" or a["maybe_fake"]) and not r.stopped_early and not r.writes_ignored and
          wrote == r.planned_bytes, f"{a['label']} {r.stopped_early} {r.writes_ignored}")
    check("...and the report says why it took long", "could not stop early" in html)
    r, a, html, wrote = run_early(base, "healthy", cursor=2 * G, in_use=True)
    check("genuine drive in use: still passes", a["label"] == "Passed", a["label"])

    r, a, html, wrote = run_early(base, "healthy", total=200 * MiB)
    check("small drive: no checks, passes", a["label"] == "Passed" and r.checks == 0, f"{a['label']} {r.checks}")


def link_suite(base):
    print("Links on the card")
    folder = os.path.join(base, "full")
    victim = os.path.join(base, "victim")
    shutil.rmtree(victim, ignore_errors=True)
    os.makedirs(victim)
    with open(os.path.join(victim, "keep.txt"), "w") as f:
        f.write("PC file")
    r, a, left = run_full(folder, "healthy", links=[(engine.TEST_DIR, victim)])
    check("test folder linked to the PC: nothing written there", os.listdir(victim) == ["keep.txt"],
          os.listdir(victim))
    check("test folder linked to the PC: link removed, test still runs", a["kind"] == "pass" and
          not os.path.lexists(os.path.join(folder, engine.TEST_DIR)), f"{a['kind']} {r.fatal_error}")
    r, a, left = run_full(folder, "healthy", wipe=True, links=[("photos", victim)])
    check("delete-all with a linked folder: PC files untouched", os.listdir(victim) == ["keep.txt"],
          os.listdir(victim))
    check("delete-all with a linked folder: link removed", "photos" not in left, left)


def full_suite(base):
    print("Full test")
    r, a, left = run_full(os.path.join(base, "f-healthy"), "healthy")
    check("healthy card passes", a["kind"] == "pass" and r.bad_bytes == 0, a["kind"])
    check("test files removed, existing file kept", left == ["photo.jpg"], left)

    r, a, left = run_full(os.path.join(base, "f-wipe"), "healthy", wipe=True)
    check("wipe: existing file deleted, card passes", left == [] and a["kind"] == "pass", f"{left} {a['kind']}")

    r, a, left = run_full(os.path.join(base, "f-swap"), "healthy", wipe=True, swap=True)
    check("card swapped before wipe: nothing deleted", left == ["photo.jpg"], left)
    check("card swapped before wipe: clear error", "no longer the drive" in (r.fatal_error or ""), r.fatal_error)
    folder = os.path.join(base, "f-swap")
    os.makedirs(os.path.join(folder, engine.TEST_DIR))          # the other card's own test folder
    sim = make_sim_drive(folder, FULL_TOTAL)
    engine.winio.get_drive_info = lambda letter: dataclasses.replace(sim, volume_serial=sim.volume_serial + 1)
    r = engine.FullTest(sim, lambda *a_, **k_: None, threading.Event(), wipe_first=True).run()
    check("card swapped before wipe: its own test folder is left alone",
          engine.TEST_DIR in os.listdir(folder) and "no longer the drive" in (r.fatal_error or ""), os.listdir(folder))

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
    check("test files removed after cancel", left == ["photo.jpg"], left)
    report.build_html(r.to_dict())                     # must render without errors

    r, a, left = run_full(os.path.join(base, "f-readonly"), "readonly")
    check("read-only card: 'not saving', not 'fake'", a["kind"] == "not_saving" and r.writes_ignored,
          f"{a['kind']} ignored={r.writes_ignored}")
    check("read-only card: stopped after the probe", r.tested_bytes == engine.PROBE_SIZE, r.tested_bytes)
    check("read-only card: probe file removed", left == ["photo.jpg"], left)
    report.build_html(r.to_dict(), "Sim", 8)

    r, a, _ = run_full(os.path.join(base, "f-discard-existing"), "discard", existing=100 * MiB, capacity=192 * MiB)
    check("fake with existing files: still fake", a["kind"] == "fake" and not r.writes_ignored, a["kind"])
    check("fake with existing files: capacity includes them (292 MiB)", a.get("usable") == 292 * MiB, a.get("usable"))
    report.build_html(r.to_dict(), "Sim", 8)

    r, a, _ = run_full(os.path.join(base, "f-full-fake"), "discard", existing=300 * MiB, capacity=0)
    check("fake already full of files: 'not saving' with the fake caveat",
          a["kind"] == "not_saving" and a["could_be_full_fake"] and not r.writes_ignored,
          f"{a['kind']} caveat={a.get('could_be_full_fake')} ignored={r.writes_ignored}")
    check("fake already full of files: whole free space tested", r.tested_bytes > 300 * MiB, r.tested_bytes)
    report.build_html(r.to_dict(), "Sim", 8)


# =================================================================== quick test
class Killed(BaseException):
    """Stands in for the app being killed or the power failing."""

class SimVolume:
    """In-memory card. phys() decides where a logical address really goes."""

    def __init__(self, length, behaviour="healthy", capacity=None, unreadable=(), write_protect=False):
        self.length, self.behaviour, self.capacity = length, behaviour, capacity
        self.unreadable, self.write_protect = unreadable, write_protect
        self.store = {}              # physical sector -> bytes
        self.serial = "SIM"
        self.gone = False
        self.disconnect_after_reads = None
        self.deny_after_writes = None
        self.kill_after_writes = None
        self.flaky = None                    # (after_n_writes, position, "garble" | "ignore")
        self.keep_newest = None              # a fake that holds only this many of the sectors written last
        self.reads = 0
        self.closed = 0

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
        if self.behaviour == "readonly":
            return                   # reports success, stores nothing
        self.writes = getattr(self, "writes", 0) + 1
        if self.kill_after_writes and self.writes > self.kill_after_writes:
            raise Killed()                   # the app is killed: nothing after this runs
        if self.behaviour == "denied" or (self.deny_after_writes and self.writes > self.deny_after_writes):
            raise WinIOError(5, "Write failed (Windows error 5: Access is denied.)")
        if self.flaky and self.writes > self.flaky[0] and pos == self.flaky[1]:
            if self.flaky[2] == "ignore":
                return                       # accepted, but the old content stays
            buf = type("B", (), {"view": memoryview(bytearray(os.urandom(n)))})()
        data = bytes(buf.view[:n])
        for k, s in enumerate(range(pos // 4096, (pos + n) // 4096)):
            if not self.beyond(s):
                self.store.pop(self.phys(s), None)               # re-added last: the newest
                self.store[self.phys(s)] = data[k * 4096:(k + 1) * 4096]
        while self.keep_newest and len(self.store) > self.keep_newest:
            del self.store[next(iter(self.store))]

    def alive(self):
        return not self.gone

    def close(self):
        self.closed += 1

    def damaged_sectors(self):
        return [p for p, v in self.store.items() if v != self.original(p)]


def run_quick(base, dev, cancel_phase=None, keep_folder=False, disk_size=None):
    folder = os.path.join(base, "appdata")
    if not keep_folder:
        shutil.rmtree(folder, ignore_errors=True)
    os.makedirs(folder, exist_ok=True)
    engine.winio.app_data_folder = lambda: folder
    engine.winio.is_testable_removable = lambda letter: letter == "Z"
    engine.winio.app_drive_letters = lambda: {"C"}
    engine.winio.device_present = lambda letter: not dev.gone
    engine.winio.list_removable_drives = lambda: []
    engine.winio.removable_writes_denied = lambda: POLICY_DENIES_WRITES[0]
    engine._LockedVolume = lambda letter: dev
    engine.QUICK_SAMPLE_SIZE = 64 * 1024
    drive = winio.DriveInfo(letter="Z", label="SIM", filesystem="exFAT", total=dev.length, free=dev.length,
                            disk_size=disk_size or dev.length + MiB, partition_length=dev.length, serial="SIM")
    engine.winio.get_drive_info = lambda letter: None if dev.gone else drive
    cancel = threading.Event()

    def emit(kind, **d):
        if cancel_phase and kind == "phase" and d["name"].startswith(cancel_phase):
            cancel.set()
    try:
        r = engine.QuickTest(drive, emit, cancel).run()
    except Killed:
        return None, None, engine.pending_backups()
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
    check("fake: no backup left behind", pend == [], len(pend))
    check("fake is not mistaken for read-only", not r.writes_ignored, r.unchanged_sectors)

    # A "2 TB" fake that holds only the newest data: the first spots written are gone by the time they are
    # checked, and the rest pass. Seen on a real stick, which was called faulty with a capacity that "looks real".
    big = 2_097_152_000_000
    dev = SimVolume(big - 16 * MiB)
    dev.keep_newest = 254 * 16
    r, a, pend = run_quick(base, dev, disk_size=big)
    html = report.build_html(r.to_dict())
    check("fake keeping only the newest data: 2 of 256 spots fail", r.bad_samples == 2 and r.cells[0] == "bad",
          f"{r.bad_samples} {r.cells[:4]}")
    check("...'faulty, possibly fake'", a["kind"] == "faulty" and a["maybe_fake"] and
          a["label"] == "Faulty, possibly fake", a["label"])
    check("...the report doesn't vouch for the capacity", "may also be a fake" in html and "looks real" not in html
          and "2,000,000 MiB" in html)
    dev = SimVolume(big - 16 * MiB)
    r, a, pend = run_quick(base, dev, disk_size=big)
    html = report.build_html(r.to_dict())
    check("all spots pass but the size is suspicious: warned", a["kind"] == "pass" and a["maybe_fake"] and
          "could still be a fake" in html and "can be used normally" not in html, a["label"])

    dev = SimVolume(L, "readonly")
    r, a, pend = run_quick(base, dev)
    check("read-only card: 'not saving', writes ignored", a["kind"] == "not_saving" and r.writes_ignored,
          f"{a['kind']} unchanged={r.unchanged_sectors} bad={r.bad_bytes // 4096}")
    check("read-only card: no backup left behind", pend == [], len(pend))

    dev = SimVolume(L, "denied")                      # Windows refuses raw writes (seen on a real PC)
    r, a, pend = run_quick(base, dev)
    check("writes refused: stopped at the write check, no verdict",
          a["kind"] == "error" and "security software" in (r.fatal_error or ""), f"{a['kind']} err={r.fatal_error}")
    check("writes refused: card untouched", not dev.damaged_sectors() and not dev.store, len(dev.store))
    check("writes refused: not called read-only", not r.writes_ignored)
    check("writes refused: no backup left behind", pend == [], len(pend))

    dev = SimVolume(L)
    dev.deny_after_writes = 256 + 10                  # test writes succeed, restore fails after 10 spots
    r, a, pend = run_quick(base, dev)
    check("restore refused: backup kept for later", len(pend) == 1, len(pend))
    check("restore refused: note says data is kept", any("saved on" in n for n in r.notes), r.notes)
    check("restore refused: result flags it for the app", r.backup_kept)
    check("restore refused: note is in the report", "saved on this PC" in report.build_html(r.to_dict(), "Sim", 8))
    if pend:
        meta = pend[0]
        check("restore refused: backup is valid", meta["_valid"])
        ok, msg = engine.restore_backup(meta)                     # still refused: kept again
        check("restore still refused: backup kept", not ok and len(engine.pending_backups()) == 1, msg)
        dev.deny_after_writes = None
        ok, msg = engine.restore_backup(engine.pending_backups()[0])
        check("restore refused: later restore puts data back", ok and not dev.damaged_sectors(), msg)
        check("restore refused: backup removed after restore", engine.pending_backups() == [])

    backup_safety_suite(base, L)
    audit_fix_suite(base, L)
    pc_full_suite(base, L)

    dev = SimVolume(L)
    dev.deny_after_writes = 1 + 200                   # security software steps in part-way through
    r, a, pend = run_quick(base, dev)
    check("writes blocked part-way: no verdict (not 'fake')", a["kind"] == "error", f"{a['kind']} {r.fatal_error}")
    check("writes blocked part-way: backup kept", len(pend) == 1 and r.backup_kept, len(pend))
    if pend:
        dev.deny_after_writes = None
        ok, msg = engine.restore_backup(pend[0])
        check("writes blocked part-way: later restore puts data back", ok and not dev.damaged_sectors(), msg)

    dev = SimVolume(L)
    dev.kill_after_writes = 1 + 50                    # killed in the middle of writing
    r, a, pend = run_quick(base, dev)
    check("killed mid-test: valid backup on disk", len(pend) == 1 and pend[0]["_valid"], pend)
    if pend:
        dev.kill_after_writes = None
        ok, msg = engine.restore_backup(pend[0])
        check("killed mid-test: restore puts data back", ok and not dev.damaged_sectors(), msg)

    dev = SimVolume(L)
    real_folder = engine.winio.app_data_folder

    calls = []

    def broken_folder():                      # fine for the free-space check, fails once the card is locked
        calls.append(1)
        if len(calls) == 1:
            return real_folder()
        raise OSError(13, "Access is denied")
    engine.winio.app_data_folder = broken_folder
    orig_run_quick_folder = run_quick.__defaults__
    try:
        drive = winio.DriveInfo(letter="Z", label="SIM", filesystem="exFAT", total=L, free=L,
                                disk_size=L + MiB, partition_length=L, serial="SIM")
        engine.winio.get_drive_info = lambda letter: drive
        engine._LockedVolume = lambda letter: dev
        r = engine.QuickTest(drive, lambda *a_, **k: None, threading.Event()).run()
    finally:
        engine.winio.app_data_folder = real_folder
    check("error right after locking: card unlocked, untouched", dev.closed == 1 and not dev.store and
          r.fatal_error, f"closed={dev.closed} err={r.fatal_error}")

    W = 9_014_124_544                                  # a test spot straddles the wrap point: sector 0 is hit
    dev = SimVolume(W, "wrap", capacity=2 * GiB)
    dev.disconnect_after_reads = 1 + 512 + 5
    r, a, pend = run_quick(base, dev)
    check("wrap onto the first sector, interrupted: backup kept", len(pend) == 1, len(pend))
    if pend:
        dev.gone, dev.disconnect_after_reads = False, None
        ok, msg = engine.restore_backup(pend[0])
        check("wrap onto the first sector: later restore puts data back", ok and not dev.damaged_sectors(),
              f"{msg} damaged={len(dev.damaged_sectors())}")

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
    dev = SimVolume(L, unreadable=[(L // 2, L)])
    r, a, pend = run_quick(base, dev)
    check("second half unreadable: 'faulty, possibly fake', not 'not genuine'", a["label"] == "Faulty, possibly fake" and
          r.read_errors > 100, f"{a['label']} {r.read_errors}")

    dev = SimVolume(L, write_protect=True)
    r, a, pend = run_quick(base, dev)
    check("write-protected: clear message", r.fatal_error and "write-protected" in r.fatal_error, r.fatal_error)
    check("write-protected: no backup left behind", pend == [], len(pend))

    dev = SimVolume(L)
    dev.disconnect_after_reads = 1 + 512 + 100            # during the check phase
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

    small_card_suite(base)
    restore_edge_suite(base, L)


def kept_backup(base, L):
    """A quick test whose restore was refused, so its backup stays behind. Returns (dev, meta)."""
    dev = SimVolume(L)
    dev.deny_after_writes = 1 + 256 + 10
    run_quick(base, dev)
    dev.deny_after_writes = None
    pend = engine.pending_backups()
    return dev, (pend[0] if pend else None)


def backup_safety_suite(base, L):
    import json
    dev, meta = kept_backup(base, L)
    with open(meta["_bin"], "r+b") as f:                   # changed after saving
        f.seek(100)
        f.write(b"X")
    ok, msg = engine.restore_backup(engine.pending_backups()[0])
    check("tampered backup refused", not ok and "changed" in msg, msg)
    check("tampered backup: card not written", len(dev.damaged_sectors()) > 0)

    for name, edit in (("position beyond the card", lambda m: m["positions"].__setitem__(-1, L * 2)),
                       ("overlapping positions", lambda m: m["positions"].__setitem__(1, m["positions"][0] + 4096)),
                       ("position 0 (boot sector)", lambda m: m["positions"].__setitem__(0, 0))):
        dev, meta = kept_backup(base, L)
        raw = json.load(open(meta["_json"], encoding="utf-8"))
        edit(raw)
        json.dump(raw, open(meta["_json"], "w", encoding="utf-8"))
        m = engine.pending_backups()[0]
        before = dict(dev.store)
        ok, msg = engine.restore_backup(m)
        check(f"forged backup ({name}) refused", not m["_valid"] and not ok and dev.store == before, msg)

    dev, meta = kept_backup(base, L)
    raw = json.load(open(meta["_json"], encoding="utf-8"))
    raw["letter"] = "C"                                      # the PC's own drive
    json.dump(raw, open(meta["_json"], "w", encoding="utf-8"))
    before = dict(dev.store)
    ok, msg = engine.restore_backup(engine.pending_backups()[0])
    check("backup pointing at the system drive refused", not ok and dev.store == before, msg)

    dev, meta = kept_backup(base, L)
    other = SimVolume(L)                                     # an untested card of the same size
    other.original = lambda ps: struct.pack("<QQ", 0xBEEF, ps) * 256      # with its own, different data
    engine._LockedVolume = lambda letter: other
    ok, msg = engine.restore_backup(engine.pending_backups()[0])
    check("restore onto an untested card: nothing written", not ok and not other.store, msg)
    check("untested card: backup kept", len(engine.pending_backups()) == 1)
    engine._LockedVolume = lambda letter: dev

    m = engine.pending_backups()[0]
    used = m["positions"][5] // 4096                         # the card was used after the test
    dev.store[used] = b"\x07" * 4096
    ok, msg = engine.restore_backup(m)
    check("card used since: new data kept, rest restored", ok and dev.store[used] == b"\x07" * 4096 and
          dev.damaged_sectors() == [used], f"{msg} damaged={dev.damaged_sectors()[:3]}")

    dev, meta = kept_backup(base, L)
    for i, p_ in enumerate(meta["positions"]):               # reformatted: nothing of the test is left
        for s_ in range(p_ // 4096, (p_ + engine.QUICK_SAMPLE_SIZE) // 4096):
            dev.store[s_] = b"\x09" * 4096
    before = dict(dev.store)
    ok, msg = engine.restore_backup(engine.pending_backups()[0])
    check("card reformatted since: nothing written, backup kept", not ok and dev.store == before and
          len(engine.pending_backups()) == 1, msg)

    raw = json.load(open(meta["_json"], encoding="utf-8"))   # an old-format backup (v1.1.0 and earlier)
    raw.pop("version")
    json.dump(raw, open(meta["_json"], "w", encoding="utf-8"))
    check("old-format backup is not used", not engine.pending_backups()[0]["_valid"])

    deep = os.path.join(engine.winio.app_data_folder(), engine.BACKUP_PREFIX + "00000000000000aa.json")
    open(deep, "w").write("[" * 100000)
    try:
        pend = engine.pending_backups()
        check("deeply nested details file: no crash, not used",
              any(m_["_json"] == deep and not m_["_valid"] for m_ in pend))
    except RecursionError:
        check("deeply nested details file: no crash, not used", False, "RecursionError")
    os.remove(deep)

    folder = engine.winio.app_data_folder()
    orphan = os.path.join(folder, engine.BACKUP_PREFIX + "0123456789abcdef.bin")
    tmp = os.path.join(folder, engine.BACKUP_PREFIX + "0123456789abcdef.json.tmp")
    open(orphan, "wb").write(b"x" * 100)
    open(tmp, "w").write("{")
    engine.pending_backups()
    check("unfinished backup (data file only) cleaned up", not os.path.exists(orphan) and not os.path.exists(tmp))


def pc_full_suite(base, L):
    print("Quick test: not enough space on the PC")
    # Too little free space: stop before the card is even opened.
    real_usage = engine.shutil.disk_usage
    engine.shutil.disk_usage = lambda path: shutil._ntuple_diskusage(10**12, 10**12 - 50 * MiB, 50 * MiB)
    dev = SimVolume(L)
    try:
        r, a, pend = run_quick(base, dev)
    finally:
        engine.shutil.disk_usage = real_usage
    check("PC low on space: reported as pc_full", r.error_kind == "pc_full" and a["kind"] == "error",
          f"{r.error_kind} {a['kind']}")
    check("PC low on space: card not touched", getattr(dev, "writes", 0) == 0 and not dev.damaged_sectors() and pend == [],
          getattr(dev, "writes", 0))
    check("PC low on space: message says how much is free", "52 MB free" in (r.fatal_error or ""), r.fatal_error)
    page = report.build_html(r.to_dict(), "Sim", 8)
    check("PC low on space: report suggests freeing space", "Free up some space on this PC" in page)

    # The PC's drive fills up while the card's data is being saved.
    real_open = getattr(engine, "open", open)

    class Full:
        def __init__(self, f):
            self.f, self.left = f, 40 * 64 * 1024

        def write(self, b):
            if self.left <= 0:
                raise OSError(28, "There is not enough space on the disk", None, 112)
            self.left -= len(b)
            return self.f.write(b)

        def __getattr__(self, k):
            return getattr(self.f, k)

        def __enter__(self):
            return self

        def __exit__(self, *a_):
            self.f.close()

    def full_open(path, mode="r", *a_, **k_):
        f = open(path, mode, *a_, **k_)
        return Full(f) if str(path).endswith(".bin") and "w" in mode else f

    engine.open = full_open
    dev = SimVolume(L)
    try:
        r, a, pend = run_quick(base, dev)
    finally:
        del engine.open
    check("PC fills up mid-save: reported as pc_full", r.error_kind == "pc_full" and a["kind"] == "error",
          f"{r.error_kind} {a['kind']} {r.fatal_error}")
    check("PC fills up mid-save: card unchanged, nothing left behind",
          not dev.damaged_sectors() and pend == [] and os.listdir(os.path.join(base, "appdata")) == [],
          os.listdir(os.path.join(base, "appdata")))


def audit_fix_suite(base, L):
    print("Quick test: fixes from the v1.1.1 audits")
    # #1: an error with no message never reads as a pass
    dev = SimVolume(L)
    real_fill = engine.Pattern.fill
    engine.Pattern.fill = lambda *a_, **k_: (_ for _ in ()).throw(MemoryError())
    try:
        r, a, pend = run_quick(base, dev)
    finally:
        engine.Pattern.fill = real_fill
    check("error with no message: reported as an error, not a pass",
          a["kind"] in ("error", "incomplete") and r.fatal_error, f"{a['kind']} err={r.fatal_error!r}")
    check("error with no message: card restored", not dev.damaged_sectors() and pend == [])
    stale = dict(r.to_dict(), fatal_error=None, completed=False)     # an old result with no message at all
    check("unfinished result with no error text isn't a pass", report.analyse(stale, 8)["kind"] != "pass",
          report.analyse(stale, 8)["kind"])

    # #2: data still saved on the PC: the report says so before anything else, whatever the verdict
    dev = SimVolume(L)
    dev.deny_after_writes = 1 + 256 + 10
    r, a, pend = run_quick(base, dev)
    page = report.build_html(r.to_dict(), "Sim", 8)
    check("backup kept: report never says 'used normally'", "can be used normally" not in page and
          "Don’t use, delete files from or reformat the drive yet" in page, a["kind"])
    check("backup kept: verdict box isn't green", 'class="verdict v-good"' not in page)
    for m in engine.pending_backups():
        engine.discard_backup(m)
    dev = SimVolume(L)
    dev.deny_after_writes = 1 + 200                   # blocked part-way, and the restore is blocked too
    r, a, pend = run_quick(base, dev)
    page = report.build_html(r.to_dict(), "Sim", 8)
    check("blocked part-way with data kept: steps say to put the data back first",
          r.backup_kept and page.index("Don’t use, delete files") < page.index("full test") and
          "you don’t need to change any settings" not in page, f"kept={r.backup_kept}")
    ok, msg = engine.restore_backup(pend[0]) if pend else (True, "")
    check("restore blocked: message doesn't send people to the full test", not ok and "full test" not in msg
          and "Don't use" in msg, msg)
    dev.deny_after_writes = None
    if pend:
        engine.restore_backup(engine.pending_backups()[0])

    # #9: Group Policy forbids writing to removable drives
    dev = SimVolume(L, "denied")
    POLICY_DENIES_WRITES[0] = True
    r, a, pend = run_quick(base, dev)
    POLICY_DENIES_WRITES[0] = False
    check("policy blocks writes: told so, not sent to security software",
          r.error_kind == "policy" and "policy" in (r.fatal_error or ""), f"{r.error_kind} {r.fatal_error}")
    page = report.build_html(r.to_dict(), "Sim", 8)
    check("policy blocks writes: report says to ask whoever manages the PC", "Ask whoever manages" in page)

    # L3: a different card was locked than the one confirmed
    dev = SimVolume(L)
    dev.serial = "OTHER"
    r, a, pend = run_quick(base, dev)
    check("card swapped just before locking: stopped, nothing written",
          "no longer the drive" in (r.fatal_error or "") and not dev.store and pend == [], r.fatal_error)

    # #9: a card that refuses every test write is judged, not "could not run"
    dev = SimVolume(L)
    real_write = dev.write

    def refuse(buf, pos, n):
        if n == engine.QUICK_SAMPLE_SIZE:
            raise WinIOError(1117, "Write failed (Windows error 1117: I/O device error)")
        return real_write(buf, pos, n)
    dev.write = refuse
    r, a, pend = run_quick(base, dev)
    check("card refusing every test write: judged faulty", a["kind"] in ("not_saving", "faulty"),
          f"{a['kind']} err={r.fatal_error}")
    for m in engine.pending_backups():
        engine.discard_backup(m)

    # #10: the card came back under another drive letter
    dev, meta = kept_backup(base, L)
    moved = winio.DriveInfo(letter="Y", serial="SIM", partition_length=L)
    engine.winio.list_removable_drives = lambda: [moved]
    check("card back under another letter is found", engine.backup_card_letter(meta) == "Y")
    engine.winio.list_removable_drives = lambda: [moved, dataclasses.replace(moved, letter="X")]
    check("two look-alike cards: original letter kept", engine.backup_card_letter(meta) == "Z")
    engine.winio.list_removable_drives = lambda: []
    engine.discard_backup(meta)

    # L1: some spots unreadable and every readable one holds other data: a different card, refused
    dev, meta = kept_backup(base, L)
    p3 = meta["positions"][3]
    for p_ in meta["positions"]:
        for k in range(p_ // 4096, (p_ + engine.QUICK_SAMPLE_SIZE) // 4096):
            dev.store[k] = b"w" * 4096
    before = dict(dev.store)
    dev.unreadable = [(p3, p3 + engine.QUICK_SAMPLE_SIZE)]
    ok, msg = engine.restore_backup(engine.pending_backups()[0])
    dev.unreadable = ()
    check("different card with an unreadable spot: nothing written", not ok and dev.store == before, msg)
    engine.discard_backup(engine.pending_backups()[0])

    # #3: only the last spots failing on a genuine card is wear, not fake capacity
    base_r = dict(engine.TestResult(mode="quick", drive={}).to_dict(), mode="quick", drive=dict(letter="Z", total=32 * GiB, disk_size=32 * GiB + MiB,
                                           partition_length=32 * GiB), tested_bytes=256 * MiB, bad_bytes=2 * MiB,
                  first_bad_offset=0, last_good_before_bad=None, aliased_sectors=0, alias_period=None,
                  completed=True, samples=256, checked_samples=256, bad_samples=2,
                  cells=["good"] * 254 + ["bad"] * 2, write_errors=0, read_errors=0)
    k = report.analyse(base_r, 32)["kind"]
    check("worn last spots on a genuine card: faulty, not fake", k == "faulty", k)
    fake = dict(base_r, bad_samples=128, cells=["good"] * 128 + ["bad"] * 128)
    check("half the card failing from one point: still fake", report.analyse(fake, 32)["kind"] == "fake")

    # #4 / #6 / L7 / L9: report files
    folder = os.path.join(base, "reports")
    shutil.rmtree(folder, ignore_errors=True)
    os.makedirs(folder)
    real_pdf = report.html_to_pdf
    report.html_to_pdf = lambda h, p_: False
    try:
        res = dict(r.to_dict(), started="2026-12-06T10:00:00")
        res["drive"] = dict(res["drive"], entries=["Holiday photos"], serial="SECRET")
        p1, _ = report.save_report(res, "Sim\tCard\n", 8, folder=folder)
        p2, _ = report.save_report(res, "Sim\tCard\n", 8, folder=folder)
    finally:
        report.html_to_pdf = real_pdf
    raws = os.listdir(os.path.join(folder, "Raw data"))
    check("same-minute HTML reports don't overwrite each other", p1 != p2 and os.path.exists(p1) and len(raws) == 2,
          f"{p1} {p2}")
    check("brand with control characters still saves", os.path.basename(p1).startswith("2026-12-06 1000 SimCard"),
          os.path.basename(p1))
    raw = open(os.path.join(folder, "Raw data", raws[0]), encoding="utf-8").read()
    check("raw data leaves out the card's file names and serial", "Holiday photos" not in raw and "SECRET" not in raw)
    check("report blocks scripts and loading", "Content-Security-Policy" in open(p1, encoding="utf-8").read())

    # L5: invisible characters in card text are dropped
    check("bidi and control characters stripped", winio.clean_text("ab\u202ecd\x07e\u200b") == "abcde")
    check("lone surrogates and separators stripped", winio.clean_text("a\ud83d\u2028b\ue000") == "ab")

    # second-round fixes
    stopped = dict(base_r, cancelled=True, completed=False, bad_samples=2,
                   cells=["good"] * 20 + ["bad"] * 2 + ["good"] * 20 + ["written"] * 214)
    a = report.analyse(stopped, 32)
    check("stopped early: spots never read back don't make a card 'fake so far'", not a.get("fake_so_far"), a)
    page = report.build_html(dict(base_r, cells=["good"] * 251 + ["bad"] * 5, bad_samples=5), "Sim", 32)
    check("failures only at the very end: report says so", "only in the last few percent" in page and
          "not in one block at the end" not in page)
    check("access denied: only Windows error 5 counts",
          engine._access_denied(WinIOError(5, "x")) and not engine._access_denied(WinIOError(13, "x"))
          and not engine._access_denied(OSError(13, "x")) and engine._access_denied(OSError(13, "x", None, 5)))

    real_handle = engine.Handle

    class Tamper(real_handle):
        def __init__(self, path, *a_, **k_):
            if str(path).endswith(".bin"):
                with open(path, "r+b") as f_:
                    f_.write(b"tampered")
            super().__init__(path, *a_, **k_)
    engine.Handle = Tamper
    dev = SimVolume(L)
    try:
        r, a, pend = run_quick(base, dev)
    finally:
        engine.Handle = real_handle
    check("saved data changed before it was locked: stopped, card untouched",
          "changed by another program" in (r.fatal_error or "") and not dev.damaged_sectors() and pend == [],
          r.fatal_error)

    folder = os.path.join(base, "wipe-names")
    shutil.rmtree(folder, ignore_errors=True)
    os.makedirs(folder)
    open(os.path.join(folder, "Private name.docx"), "w").close()
    real_remove = engine._remove_any
    engine._remove_any = lambda path: (_ for _ in ()).throw(PermissionError(13, "Access is denied", path))
    try:
        engine.wipe_drive(make_sim_drive(folder, FULL_TOTAL))
        msg = ""
    except OSError as e:
        msg = winio.describe(e)
    finally:
        engine._remove_any = real_remove
    check("file that can't be deleted: error doesn't name it", msg and "Private" not in msg, msg)


def restore_edge_suite(base, L):
    print("Quick test: restore edge cases")
    size = engine.QUICK_SAMPLE_SIZE

    # A: power cut left one spot unreadable; every other spot is already back to its original data
    dev, meta = kept_backup(base, L)
    p3 = meta["positions"][3]
    dev.store = {k: v for k, v in dev.store.items() if not p3 // 4096 <= k < (p3 + size) // 4096}
    dev.store = {k: v for k, v in dev.store.items() if v == dev.original(k)}
    for s_ in range(p3 // 4096, (p3 + size) // 4096):
        dev.store[s_] = b"\x55" * 4096                        # torn test data
    dev.unreadable = [(p3, p3 + size)]
    ok, msg = engine.restore_backup(engine.pending_backups()[0])
    dev.unreadable = ()
    check("unreadable spot is written back, not skipped", ok and not dev.damaged_sectors(), msg)
    check("unreadable spot: backup removed after restoring", engine.pending_backups() == [])

    # Planted look-alike: right header (magic + run id + a valid position) but the wrong content
    dev, meta = kept_backup(base, L)
    pat = engine.Pattern(meta["_run_id"], size)
    j = meta["positions"][7]
    fake_blk = pat.block(j, 4096)[:24] + b"\xEE" * (4096 - 24)
    dev.store[(j + 4096) // 4096] = fake_blk
    ok, msg = engine.restore_backup(engine.pending_backups()[0])
    check("look-alike test block is left alone", ok and dev.store[(j + 4096) // 4096] == fake_blk, msg)

    # Half-written block: the first 512 bytes kept the original, the rest is test data
    dev, meta = kept_backup(base, L)
    j = meta["positions"][9]
    blk = engine.Pattern(meta["_run_id"], size).block(j, 0)
    dev.store[j // 4096] = dev.original(j // 4096)[:512] + blk[512:]
    ok, msg = engine.restore_backup(engine.pending_backups()[0])
    check("half-written test block is restored", ok and not dev.damaged_sectors(), msg)

    # C: a fake card killed after saving but before writing anything
    dev = SimVolume(L, "discard", capacity=3 * GiB)
    dev.kill_after_writes = 1                                  # the write check passes, then killed
    r, a, pend = run_quick(base, dev)
    if pend:
        ok, msg = engine.restore_backup(pend[0])
        check("fake killed before writing: saved data cleared, nothing written",
              ok and not dev.damaged_sectors() and engine.pending_backups() == [], msg)
    else:
        check("fake killed before writing: saved data cleared, nothing written", False, "no backup saved")

    # B: a working spot doesn't hold its data after restoring
    r0, a0, pend = run_quick(base, SimVolume(L))
    dev = SimVolume(L)
    dev.flaky = (1 + 256, r0.drive["sample_positions"][20], "garble")
    r, a, pend = run_quick(base, dev)
    check("spot garbled after restoring: counted as faulty, no dead-end backup",
          a["kind"] != "pass" and pend == [] and r.cells[20] == "bad", f"{a['kind']} pend={len(pend)}")
    dev = SimVolume(L)
    dev.flaky = (1 + 256, r0.drive["sample_positions"][20], "ignore")
    r, a, pend = run_quick(base, dev)
    check("spot still holding test data after restoring: backup kept", len(pend) == 1 and r.backup_kept,
          len(pend))
    if pend:
        dev.flaky = None
        ok, msg = engine.restore_backup(pend[0])
        check("spot still holding test data: later restore fixes it", ok and not dev.damaged_sectors(), msg)


def small_card_suite(base):
    for size in (8 * MiB, 128 * MiB):
        dev = SimVolume(size)
        r, a, pend = run_quick(base, dev)
        pos = r.drive["sample_positions"]
        check(f"{size // MiB} MiB card: spots don't overlap",
              all(b - a_ >= engine.QUICK_SAMPLE_SIZE for a_, b in zip(pos, pos[1:])), len(pos))
        check(f"{size // MiB} MiB healthy card: no bad spots", r.fatal_error is None and r.bad_samples == 0
              and a["kind"] in ("pass", "partial_pass"), f"{a['kind']} bad={r.bad_samples} err={r.fatal_error}")
        check(f"{size // MiB} MiB card restored, no backup", not dev.damaged_sectors() and pend == [])


# =================================================================== report-only cases
def edge_handoff_suite(base):
    print("PDF: Edge hands the job to another process")
    import subprocess as sp
    import time as tm
    pdf_bytes = b"%PDF-1.7" + bytes([10]) + b"x" * 5000 + bytes([10]) + b"%%EOF" + bytes([10])

    class FakeEdge:
        """msedge.exe that exits at once; the PDF turns up after `delay` seconds (or never)."""
        def __init__(self, args, **kw):
            out = next(a.split("=", 1)[1] for a in args if a.startswith("--print-to-pdf="))
            self.pid = 0
            if FakeEdge.delay is not None:
                def later():
                    tm.sleep(FakeEdge.delay)
                    with open(out + ".part", "wb") as f:
                        f.write(pdf_bytes)
                    os.replace(out + ".part", out)
                threading.Thread(target=later, daemon=True).start()

        def wait(self, timeout=None):
            return 0

    real = (report.subprocess.Popen, report.find_edge, report.EDGE_AFTER_EXIT, report.time.sleep)
    report.subprocess.Popen, report.find_edge = FakeEdge, lambda: "msedge.exe"
    folder = os.path.join(base, "edge")
    os.makedirs(folder, exist_ok=True)
    html_path, pdf_path = os.path.join(folder, "r.html"), os.path.join(folder, "r.pdf")
    open(html_path, "w").write("<html></html>")
    try:
        FakeEdge.delay = 2
        t = tm.time()
        ok = report.html_to_pdf(html_path, pdf_path)
        check("Edge exits at once, PDF comes 2 s later: PDF used", ok and os.path.exists(pdf_path),
              f"{ok} {tm.time() - t:.1f}s")
        check("...on the first try", tm.time() - t < 8, f"{tm.time() - t:.1f}s")
        os.remove(pdf_path)
        FakeEdge.delay = None
        report.EDGE_AFTER_EXIT = 1
        report.time.sleep = lambda s_: real[3](min(s_, 0.25))
        t = tm.time()
        ok = report.html_to_pdf(html_path, pdf_path)
        check("Edge never makes the PDF: gives up, not stuck", not ok and tm.time() - t < 15, f"{tm.time() - t:.1f}s")
    finally:
        report.subprocess.Popen, report.find_edge, report.EDGE_AFTER_EXIT, report.time.sleep = real
    check("half-written PDF isn't taken as done", report._pdf_complete(html_path) is None)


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
    unreadable = dict(base, drive=whole, bad_bytes=GiB, good_bytes=0, first_bad_offset=0, read_errors=GiB // (4 * MiB),
                      garbage_sectors=GiB // 4096, cells=["bad"] * 128)
    k = report.analyse(unreadable, None)["kind"]
    check("unreadable card: 'faulty', not 'not saving'", k == "faulty", k)
    report.build_html(unreadable)
    for n, want in [(33_554_432_000, True), (2_097_152_000_000, True), (64 * GiB, True), (1024 * GiB, True),
                    (15_728_640_000, False), (31_457_280_000, False), (31_914_983_424, False),
                    (2_000_398_934_016, False), (0, False)]:
        check(f"size {n:,}: {'suspicious' if want else 'ordinary'}", report.suspicious_size(n) == want)
    round_full = dict(base, drive=dict(whole, disk_size=33_554_432_000, partition_length=33_549_156_352))
    a = report.analyse(round_full, None)
    check("full test passed: a round size alone isn't held against it", a["label"] == "Passed", a["label"])
    newest = dict(base, drive=whole, tested_bytes=32 * GiB, bad_bytes=28 * GiB, first_bad_offset=0,
                  garbage_sectors=28 * GiB // 4096, cells=["bad"] * 112 + ["good"] * 16)
    a = report.analyse(newest, None)
    check("full test, only the newest data kept: 'faulty, possibly fake'", a["label"] == "Faulty, possibly fake", a["label"])
    report.build_html(newest)
    half = 16 * GiB
    for early in (False, True):
        how = "stopped early" if early else "filled"
        errs = dict(base, drive=whole, tested_bytes=28 * GiB, bad_bytes=12 * GiB, first_bad_offset=half, stopped_early=early,
                    garbage_sectors=12 * GiB // 4096, read_errors=12 * GiB // (4 * MiB), cells=["good"] * 73 + ["bad"] * 55)
        a, page = report.analyse(errs, None), report.build_html(errs)
        check(f"full test ({how}), read errors from one point on: 'faulty, possibly fake'", a["label"] ==
              "Faulty, possibly fake" and "not in one block" not in page and "17.2 GB onwards" in page, a["label"])
        silent = dict(errs, read_errors=10)
        check(f"full test ({how}), the same loss but silent: 'not genuine'", report.analyse(silent, None)["kind"] == "fake")
    passed = report.build_html(dict(base, drive=whole))
    check("a pass says it doesn't prove the drive is genuine", "doesn’t prove the drive is genuine" in passed and
          "certain" not in passed)
    few = dict(base, drive=whole, bad_bytes=MiB, first_bad_offset=5 * MiB, garbage_sectors=256)
    check("a few scattered errors: plain 'faulty'", report.analyse(few, None)["label"] == "Faulty")
    check("unreadable card isn't called possibly fake", report.analyse(unreadable, None)["label"] == "Faulty")
    big = dict(whole, total=2_096_639_016_960, disk_size=2_097_152_000_000, partition_length=2_097_135_222_784)
    full_fake = dict(base, drive=big, existing_bytes=100 * 10**9, bad_bytes=GiB, good_bytes=0, first_bad_offset=0,
                     garbage_sectors=GiB // 4096, cells=["bad"] + ["untested"] * 127, stopped_early=True)
    a = report.analyse(full_fake, None)
    check("large fake already full of files: 'not saving', says it could be a fake", a["kind"] == "not_saving" and
          "could also be a fake" in report.build_html(full_fake), a["label"])
    wrap_files = dict(base, drive=whole, existing_bytes=GiB, alias_period=2 * GiB, aliased_sectors=1000,
                      tested_bytes=8 * GiB, bad_bytes=7 * GiB, first_bad_offset=GiB, cells=["bad"] * 128)
    a = report.analyse(wrap_files, None)
    check("wrap-around with files: failed area excludes files", a["failed"] == 7 * GiB, a["failed"])
    # The real fake card: 4.25 GB real, and 1 GB of used space. Where that 1 GB is changes what the report may say.
    fb = 4_252_155_904
    files = dict(base, drive=whole, existing_bytes=10**9, planned_bytes=30 * 10**9, tested_bytes=6 * GiB,
                 bad_bytes=6 * GiB - fb, first_bad_offset=fb, first_bad_place=fb, stopped_early=True,
                 garbage_sectors=(6 * GiB - fb) // 4096, cells=["good"] * 18 + ["bad"] * 8 + ["untested"] * 102)
    a, page = report.analyse(files, None), report.build_html(files)
    check("files beyond the real memory: says they're probably damaged", a["kind"] == "fake" and a["usable"] == fb and
          a["files_beyond"] == 10**9 and "are probably damaged" in page, a["files_beyond"])
    check("...and the map shows them as a block of their own", 'class="files c-x"' in page and
          "Existing files (not tested)" in page and "comes after" not in page)
    inside = dict(files, first_bad_offset=fb - 10**9, bad_bytes=6 * GiB - fb + 10**9)
    a, page = report.analyse(inside, None), report.build_html(inside)
    check("files inside the real memory: only says they may be damaged", a["files_beyond"] == 0 and
          "may already be damaged" in page, a["files_beyond"])
    half = dict(files, first_bad_offset=fb - 5 * 10**8, bad_bytes=6 * GiB - fb + 5 * 10**8)
    check("files partly beyond: counts only that part", report.analyse(half, None)["files_beyond"] == 5 * 10**8)
    check("no files on the drive: no files block", 'class="files c-x"' not in report.build_html(dict(files, existing_bytes=0)))


if __name__ == "__main__":
    work = sys.argv[1]
    os.makedirs(work, exist_ok=True)
    originals = {k: getattr(winio, k) for k in ("get_drive_info", "device_present", "is_testable_removable",
                                                "app_drive_letters", "app_data_folder", "list_removable_drives",
                                                "removable_writes_denied", "file_place")}
    try:
        full_suite(work)
        for k, v in originals.items():
            setattr(winio, k, v)
        early_suite(work)
        for k, v in originals.items():
            setattr(winio, k, v)
        link_suite(work)
        for k, v in originals.items():
            setattr(winio, k, v)
        quick_suite(work)
        report_suite()
        edge_handoff_suite(work)
    finally:
        for k, v in originals.items():
            setattr(winio, k, v)
    print("\nALL PASSED" if not FAILS else f"\n{len(FAILS)} FAILED: {FAILS}")
    sys.exit(1 if FAILS else 0)
