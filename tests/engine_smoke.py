"""Runs both tests against simulated cards, so the engine and verdict logic can be checked
without real hardware. Usage:
    python -m tests.engine_smoke <empty work folder>

Full test: the "card" is a folder on the local disk, and a wrapper around the file handle
makes it behave like a fake card (drops data, wraps around, disconnects, ...).
Quick test: the locked volume is replaced by an in-memory device with the same behaviours,
and every scenario also checks that the card's original data was put back."""
import collections
import dataclasses
import os
import shutil
import struct
import sys
import threading

from flashtester import __version__, engine, report, winio
from flashtester.winio import WinIOError

MiB, GiB = 2**20, 2**30
REAL_LOCK = engine._LockedVolume        # the suites below replace it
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


def run_full(folder, behaviour, cancel_at=None, existing=0, wipe=False, swap=False, links=(), hook=None, **kw):
    """behaviour: healthy | discard | wrap | disconnect | unopenable | readonly.
    hook(op, x): called for each test file (op "create" or "open") and each write (op "write"), and may raise.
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
            if hook and name[:4].isdigit():
                hook("create" if write else "open", idx * engine.FILE_SIZE)
            super().__init__(path, write, create, share)
            self.base, self.pos = idx * engine.FILE_SIZE, 0
            self.probe = not name[:4].isdigit()

        def write(self, buf, n):
            if hook and not self.probe:
                hook("write", self.base + self.pos)
            super().write(buf, n)
            self.pos += n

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
    saved_lock = engine._LockedVolume
    engine._LockedVolume = lambda letter, write=True: type("V", (), {"close": lambda self: None})()
    cancel = threading.Event()

    def emit(kind, **d):
        if cancel_at and kind == "progress" and d["done"] >= cancel_at:
            cancel.set()
    t = engine.FullTest(sim, emit, cancel, wipe_first=wipe)
    state["pat"] = engine.Pattern(t.run_id, engine.FULL_CHUNK)
    try:
        r = t.run()
    finally:
        engine.Handle, engine._LockedVolume = real_handle, saved_lock
    a = report.analyse(r.to_dict(), 32)
    left = os.listdir(folder)
    return r, a, left


def run_early(base, behaviour, capacity=0, total=8 * GiB, existing=0, cancel_at=None, zone=None, cursor=0,
              in_use=False, glitch=0, files_beyond=False, disk_size=None, keep=0, tail=512 * MiB):
    """Full test on a large simulated drive. Only remembers which data each 4 MB piece holds, not the data.
    behaviour: healthy | discard | newest | wrap | zone (a bad patch) | dead (nothing can be read back)
    | dying (fine until 2 GiB is written, then nothing is readable)
    | heal (data past `capacity` reads back wrong while the drive is still being filled, and right afterwards)
    | buffer (keeps the first part, then holds only the newest `keep` bytes it was sent, as the real "2 TB" stick seems to)
    | leaky (keeps the first part, then drops most of what follows but keeps about one piece in eight, scattered, as a real "2 TB" stick
    did: the first 3.42 GB intact, then 88% of the next 1.95 GB lost, with no errors).
    disk_size: the size the drive reports, if not just above total.
    cursor: Windows carries on writing from here, unless the drive can be taken offline first (in_use: it can't).
    tail: how far past the first loss the test must write before it stops (STOP_TAIL, scaled down like the other limits)."""
    folder = os.path.join(base, "early")
    shutil.rmtree(folder, ignore_errors=True)
    os.makedirs(folder)
    sim = make_sim_drive(folder, total, existing)
    if disk_size:
        sim = dataclasses.replace(sim, disk_size=disk_size)
    engine.winio.get_drive_info = lambda letter: sim
    engine.winio.is_testable_removable = lambda letter: True
    engine.winio.device_present = lambda letter: True
    C = engine.FULL_CHUNK
    held, probe = {}, {}                                  # physical piece -> position of the data in it
    top = {"v": 0}
    where, seen = {"v": cursor}, {}
    recent = collections.deque()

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
            if behaviour == "buffer" and place(x) >= capacity:
                held[x] = x
                recent.append(x)
                while recent and top["v"] - recent[0] > keep:
                    held.pop(recent.popleft(), None)
                return
            if behaviour == "leaky" and place(x) >= capacity and (x // C * 2654435761 >> 9) % 8:
                return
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
            if behaviour == "heal" and x >= capacity and top["v"] < total - 128 * MiB:
                buf.view[:n] = bytes(n)                  # wrong while the drive is being filled, fine once it is full
                return
            src = held.get(x % capacity if behaviour == "wrap" else x)
            if src is None:
                buf.view[:n] = bytes(n)
            else:
                state["pat"].fill(buf, src, n)

        def seek(self, offset):
            self.pos = offset

        def close(self):
            pass

    names = ("Handle", "FILE_SIZE", "CHECK_FIRST", "STOP_BYTES", "STOP_TAIL", "_LockedVolume")
    saved = [getattr(engine, k) for k in names]
    saved_place = winio.file_place
    engine._LockedVolume = lock
    # files_beyond: the existing files are past the real memory, so the test data starts at 0
    winio.file_place = lambda path, offset=0: (Dev(path, False).base + offset + where["v"]
                                               + (0 if files_beyond else existing))
    engine.Handle, engine.FILE_SIZE, engine.CHECK_FIRST, engine.STOP_BYTES = Dev, 128 * MiB, 256 * MiB, 256 * MiB
    engine.STOP_TAIL = tail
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
    # The test keeps writing until STOP_TAIL (here 512 MiB, scaled down like the other limits) past the first loss.
    check("fake (discards data): found early, after writing the set amount past the first loss",
          a["kind"] == "fake" and r.stopped_early and 1.5 * G <= wrote <= 1.7 * G, f"{a['label']} {wrote / G:.2f}")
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
          wrote <= 1.7 * G, f"{a['label']} displaced={r.displaced} {wrote / G:.2f}")
    check("...real capacity measured", a["usable"] == G, a["usable"])
    check("...report explains it", "Older data disappeared" in html and "real storage ends here" not in html)

    r, a, html, wrote = run_early(base, "newest", capacity=100 * MiB)
    check("fake keeping only the newest 100 MB: found early, never a pass", a["kind"] in ("fake", "faulty") and
          (a["kind"] == "fake" or a["maybe_fake"]) and r.stopped_early and wrote <= 1.2 * G, f"{a['label']} {wrote / G:.2f}")

    # The real "2 TB" stick (2,000,000 MiB) seen with 1.2.2: 5.37 GB written, the first 3.42 GB intact, then 88% of
    # the next 1.95 GB silently lost, stopped early. 88% is just under the 90% a "not genuine" verdict needs, so it
    # was "Faulty, possibly fake" (right under V1), but the report must not talk about the drive's end.
    big = 2_097_152_000_000
    cap = int(3.42e9) // engine.FULL_CHUNK * engine.FULL_CHUNK
    r, a, html, wrote = run_early(base, "leaky", capacity=cap, total=big - 16 * MiB, disk_size=big)
    tail = r.tested_bytes - (r.first_bad_offset or 0)
    check("'2 TB' stick keeping 1 piece in 8 past 3.4 GB: first loss at 3.4 GB, between 80% and 90% of the rest lost",
          abs((r.first_bad_offset or 0) - cap) <= 4 * MiB and 0.8 < r.bad_bytes / tail < 0.9,
          f"{r.first_bad_offset} {r.bad_bytes / tail if tail else 0:.3f}")
    check("...stops early, 'faulty, possibly fake', not 'not genuine'",
          a["label"] == "Faulty, possibly fake" and r.stopped_early and not a["displaced"] and a["big_loss"]
          and wrote < 8 * G, f"{a['label']} displaced={a['displaced']} {wrote / G:.2f}")
    check("...says the data was lost or wrong, in what was written before the stop",
          "Data was lost or wrong in" in html and "written before the test stopped" in html
          and "Errors were found" not in html, html.count("lost or wrong"))
    check("...doesn't talk about the end of a drive it didn't reach", "end of the drive" not in html)
    check("...the map legend doesn't say 'errors' for silent loss",
          "Some errors" not in html and ("Some data lost or wrong" in html or 'c-p' not in html))
    check("...mentions the suspiciously round size, as a quick test would", "2,000,000 MiB" in html)

    # The real "2 TB" stick seems to keep the newest data it was sent in a small buffer. Stopping soon after the first loss
    # left those few survivors a large share of what had been written past it (88%, under the 90% "not genuine" needs);
    # writing more past it (STOP_TAIL) lets the loss show as it is.
    r, a, html, wrote = run_early(base, "buffer", capacity=G, keep=128 * MiB, tail=256 * MiB)
    check("buffer fake, stopped soon after the first loss: between 50% and 90% lost, 'faulty, possibly fake'",
          a["label"] == "Faulty, possibly fake" and a["big_loss"] and 0.5 <= a["tail_share"] < 0.9,
          f"{a['label']} {a['tail_share']}")
    check("...the report explains why it isn't 'not genuine'", "Not quite everything after the first loss" in html and
          "possibly fake” rather than “not genuine" in html)
    r, a, html, wrote = run_early(base, "buffer", capacity=G, keep=128 * MiB, tail=2 * G)
    check("buffer fake, written 2 GiB past the first loss: 'not genuine', real capacity exact",
          a["kind"] == "fake" and a["usable"] == G and r.stopped_early and 3 * G <= wrote <= 3.2 * G,
          f"{a['label']} {a.get('usable')} {wrote / G:.2f}")
    r, a, html, wrote = run_early(base, "discard", capacity=3 * G // 10, total=3 * G // 2 // engine.FULL_CHUNK * engine.FULL_CHUNK,
                                  tail=4 * G)
    check("small drive: less than the tail left, so everything is written, like a normal full test: not stopped early",
          a["kind"] == "fake" and not r.stopped_early and wrote == r.planned_bytes and
          abs(a["usable"] - 3 * G // 10) <= 4 * MiB and "The test stopped early" not in html,
          f"{a['label']} {r.stopped_early} {wrote / G:.2f} {a.get('usable')}")
    # Found in review: with little free space the extra writing reaches the end, and then "samples were lost but all
    # read back fine afterwards" must still give no clear result, not a pass.
    r, a, html, wrote = run_early(base, "heal", capacity=G, total=3 * G, tail=4 * G)
    check("samples lost while filling but fine afterwards, drive filled to the end: no clear result, not a pass",
          a["kind"] == "incomplete" and "no clear result" in html, f"{a['label']} {r.stopped_early} {r.fatal_error}")
    r, a, html, wrote = run_early(base, "dead", tail=2 * G)
    check("a drive that can't be read stops at once; more writing wouldn't change that", a["label"] == "Faulty" and
          r.stopped_early and wrote <= 0.5 * G, f"{a['label']} {wrote / G:.2f}")
    r, a, html, wrote = run_early(base, "discard", capacity=G, tail=2 * G, cancel_at=int(1.6 * G))
    check("cancelled while writing past the first loss: incomplete, not 'stopped early'", a["kind"] == "incomplete" and
          not r.stopped_early and r.cancelled, f"{a['kind']} {r.stopped_early}")

    r, a, html, wrote = run_early(base, "wrap", capacity=G)
    check("wrap-around fake: found early, capacity exact", a["kind"] == "fake" and a["wrap"] and a["usable"] == G and
          wrote <= 1.7 * G, f"{a['label']} {a.get('usable')} {wrote / G:.2f}")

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
    # The data lies past the real memory, so nothing of it is kept. It is checked all the same (the drive can't be
    # taken offline, so Windows carries on from where it stopped) and the test stops early, but with nothing good
    # below the loss it only knows an upper limit, and never says "not genuine" (V1).
    check("...drive in use, so Windows can't start at the beginning: stops early all the same, 'faulty, possibly fake', "
          "never 'not genuine' or 'not saving'", a["label"] == "Faulty, possibly fake" and r.stopped_early and
          not r.at_start and a["upper"] and not r.writes_ignored and not a["not_saving"] and wrote < 2 * G,
          f"{a['label']} {r.stopped_early} {r.writes_ignored} {wrote / G:.2f}")
    check("...the report says where the data started and that the part before was not tested; no capacity is claimed",
          "did not start at the beginning of the drive" in html and "was not tested" in html and
          "real memory ends before" in html and "real storage ends here" not in html and "Only about" not in html,
          html.count("real memory ends before"))
    check("...and the next step is to unplug, plug in again and repeat the test", "unplug the drive, plug it in again" in html)
    check("...and the note that the part before the first file was not tested is in the report (it stopped early)",
          "before the first test file was not tested" in html, "")
    # Found in review: old data vanishing is proof of a fake wherever the data lies, and then the "upper limit" text
    # (which says nothing was kept) must not appear next to a "not genuine" verdict.
    r, a, html, wrote = run_early(base, "newest", capacity=G, cursor=2 * G, in_use=True)
    check("fake keeping only the newest data, its test data away from the start: still 'not genuine', and no "
          "'upper limit' text contradicting it", a["kind"] == "fake" and a["displaced"] and not a["upper"] and
          "did not start at the beginning of the drive" not in html, f"{a['label']} {a['upper']}")
    # If Windows can't say where the data lay, a real size can't be stated: no 'not genuine'.
    r, a, html, wrote = run_early(base, "discard", capacity=G)
    d = r.to_dict()
    d.update(at_start=False, first_bad_place=None)
    a2 = report.analyse(d, None)
    check("data away from the start, place unknown: no capacity is stated, 'faulty, possibly fake'",
          a2["kind"] == "faulty" and a2["maybe_fake"], f"{a2['label']} {a2.get('usable')}")
    d2 = r.to_dict()
    d2.update(at_start=False, first_bad_place=10 * G, first_bad_offset=4096)
    a3 = report.analyse(d2, None)
    check("data away from the start and only 4 KB kept before the loss: no size stated, not 'not genuine'",
          a3["kind"] == "faulty" and a3["maybe_fake"], f"{a3['label']} {a3.get('usable')}")
    d2.update(first_bad_offset=0, bad_bytes=int(0.5 * d2["tested_bytes"]))
    a4 = report.analyse(d2, None)
    check("...and the 'nothing was kept' text only when (nearly) everything was lost", not a4["upper"], a4["upper"])
    # More cases found in review.
    r, a, html, wrote = run_early(base, "discard", capacity=G, cursor=G // 2, in_use=True)
    check("data away from the start, but good data below the loss: 'not genuine', real memory from where the data lay",
          a["kind"] == "fake" and not a["upper"] and a["usable"] == G and not r.at_start,
          f"{a['label']} {a['upper']} {a.get('usable')}")
    # Found on the real "2 TB" stick (1.2.3 exe): "The first 3.42 GB works. Every block ... read back" overclaimed, as the
    # first 2.1 GB of the drive, before the first test file, was never tested (V8, V13).
    check("...the report says where the tested data began and that the part before it was not tested, not 'the first X works'",
          "Real storage ends at about" in html and "were not tested" in html and
          "Every block in this area read back exactly as written" not in html and "The first 1.00 GB works" not in html,
          "")
    # Found by the 1.2.3 wording review: odd places must never bring back "the first X works", or give odd sizes.
    d = r.to_dict()
    for name, kw, want in (("place before the offset", dict(first_bad_place=G // 2, first_bad_offset=G), "did not start"),
                           ("place beyond the drive", dict(first_bad_place=10**13), "did not start"),
                           ("data began right at the start", dict(first_bad_place=G + 5 * MiB, first_bad_offset=G), "did not start"),
                           ("data began 2 GB in", dict(first_bad_place=3 * G, first_bad_offset=G), "were not tested")):
        d2 = dict(d, at_start=False, **kw)
        a2, h2 = report.analyse(d2, None), report.build_html(d2, "Sim", 8)
        check(f"away from the start, {name}: never 'the first X works'; says what was not tested",
              a2["kind"] != "fake" or ("Every block in this area read back exactly as written" not in h2 and
                                       "Real storage ends at about" in h2 and want in h2 and "-0.0" not in h2 and "0.0 GB" not in h2),
              a2["label"])
    d3 = dict(d, at_start=False, existing_bytes=40 * G, first_bad_place=G + 40 * G, first_bad_offset=G,
              drive=dict(d["drive"], total=300 * G, partition_length=300 * G, disk_size=300 * G))
    a3, h3 = report.analyse(d3, None), report.build_html(d3, "Sim", 8)
    check("away from the start with existing files: the part before the test data is said to be untested too",
          a3["kind"] != "fake" or "before the test data started was not tested" in h3, a3["label"])
    r, a, html, wrote = run_early(base, "zone", zone=(0, G), cursor=2 * G, in_use=True, tail=2 * G)
    check("data away from the start, the first GiB lost and the rest kept: no 'nothing was kept' text",
          not a["upper"] and "none of it was kept" not in html and "real memory ends before" not in html,
          f"{a['label']} {a['upper']}")
    r, a, html, wrote = run_early(base, "dead", cursor=2 * G, in_use=True)
    check("a drive that can't be read, its data away from the start: plain 'faulty', no claim about real memory",
          a["label"] == "Faulty" and not a["upper"] and "real memory ends before" not in html, f"{a['label']} {a['upper']}")
    r, a, html, wrote = run_early(base, "discard", capacity=G)
    d3 = r.to_dict()
    d3.pop("at_start")
    check("a saved result without 'at_start' (older version) is judged as before",
          report.analyse(d3, None)["kind"] == "fake" and not report.analyse(d3, None)["upper"], "")
    r, a, html, wrote = run_early(base, "healthy", cursor=2 * G, in_use=True)
    check("genuine drive with its data away from the start: passes, no early stop, nothing failed",
          a["label"] == "Passed" and not r.at_start and not r.stopped_early and r.bad_bytes == 0 and
          wrote == r.planned_bytes and r.check_lost == 0, f"{a['label']} {r.stopped_early} {r.bad_bytes}")
    check("...filled to the end, so nothing was left untested and the report doesn't say the start wasn't",
          not any("was not tested" in x for x in r.notes), r.notes)
    r, a, html, wrote = run_early(base, "zone", zone=(G // 2, G // 2 + 200 * MiB), cursor=2 * G, in_use=True)
    check("genuine drive with a bad patch and its data away from the start: filled completely, 'faulty', not fake",
          a["label"] == "Faulty" and not r.stopped_early and wrote == r.planned_bytes, f"{a['label']} {r.stopped_early}")

    # Each check's figures are kept, not just the last, so a result file shows whether what the drive held stopped growing.
    r, a, html, wrote = run_early(base, "discard", capacity=G)
    h = r.check_history
    check("every check is recorded, the last one matching the summary figures",
          len(h) == r.checks >= 2 and h[-1] == [r.check_written, r.check_spots, r.check_lost] and
          all(x[0] < y[0] for x, y in zip(h, h[1:])), h)
    r, a, html, wrote = run_early(base, "healthy")
    check("healthy drive: every check shows nothing lost", r.check_history and all(x[2] == 0 for x in r.check_history),
          r.check_history)
    check("the result says which version ran the test", r.to_dict()["app_version"] == __version__, r.app_version)

    r, a, html, wrote = run_early(base, "healthy", total=200 * MiB)
    check("small drive: no checks, passes", a["label"] == "Passed" and r.checks == 0, f"{a['label']} {r.checks}")

    # Found in review, fixed afterwards: a handful of misplaced blocks among much lost data is no wrap-around, and
    # must not give a "real size" (V1, V8); nor may it change what the report says about earlier data and existing files.
    r, a, html, wrote = run_early(base, "discard", capacity=G, existing=2 * G)
    d = r.to_dict()
    bad = d["bad_bytes"]
    for n, wrap in ((3, False), (112, False), (bad // 4096, True)):
        a2 = report.analyse(dict(d, alias_period=G + 2 * G, aliased_sectors=n), None)
        check(f"{n} misplaced blocks among {bad / MiB:.0f} MiB lost: wrap-around is {wrap}", a2["wrap"] is wrap,
              f"{a2['label']} wrap={a2['wrap']}")
    a2 = report.analyse(dict(d, alias_period=G + 2 * G, aliased_sectors=112), None)
    h2 = report.build_html(dict(d, alias_period=G + 2 * G, aliased_sectors=112), "Sim", 8)
    check("...a few misplaced blocks: still 'not genuine', real memory as measured, not the 'period'",
          a2["kind"] == "fake" and a2["usable"] == 3 * G, f"{a2['label']} {a2['usable']}")
    check("...the report says earlier data survived, and warns about the existing files",
          "Earlier data survived" in h2 and "Earlier data was overwritten" not in h2 and "existing files" in h2)
    h3 = report.build_html(dict(d, aliased_sectors=bad // 4096), "Sim", 8)
    check("...but when the mixed-up blocks are most of the loss, it says earlier data was overwritten",
          "Earlier data was overwritten" in h3 and "Earlier data survived" not in h3)

    # Found in review, fixed afterwards: a nearly full drive (files fill most of it) whose last bit of free space
    # fails is a few percent of the drive however early the test stopped (4 GiB written past the first loss).
    r, a, html, wrote = run_early(base, "discard", capacity=G)
    d = r.to_dict()
    big = 256 * 10**9
    tail = 4 * 2**30
    end = dict(d, drive=dict(d["drive"], total=big, partition_length=big, disk_size=big + 2**20), stopped_early=True,
               first_bad_offset=100 * 10**9, tested_bytes=100 * 10**9 + tail, bad_bytes=tail, first_bad_place=250 * 10**9,
               planned_bytes=105 * 10**9, at_start=True, existing_bytes=150 * 10**9, aliased_sectors=0, alias_period=None,
               displaced=False)
    a2 = report.analyse(end, None)
    check("nearly full drive, the last 5 GB of its free space lost, stopped early: not 'not genuine'",
          a2["kind"] == "faulty", f"{a2['label']}")
    a3 = report.analyse(dict(end, planned_bytes=2 * 10**12), None)
    check("...but the same loss with most of the drive still to be written is 'not genuine'", a3["kind"] == "fake",
          f"{a3['label']}")
    # Found by the Opus review: read errors, a tiny loss and old results must not be judged by the new rules.
    a4 = report.analyse(dict(end, read_errors=int(tail // (4 * 2**20)), bad_bytes=tail), None)
    check("...but the same loss as read errors (not silent loss): the old reading stays, 'possibly fake' with errors",
          a4["kind"] != "faulty" or a4["maybe_fake"] or a4["errors_from"] is not None, f"{a4['label']} {a4['errors_from']}")
    old = dict(end); old.pop("planned_bytes")
    check("...an old result without planned_bytes is judged as before (no new rule)", report.analyse(old, None)["kind"] == "fake")
    # wrap-around: unreadable files are not silent loss, so they don't hide a real wrap-around; a tiny loss is none
    r, a, html, wrote = run_early(base, "discard", capacity=G, existing=2 * G)
    d = r.to_dict()
    bad = d["bad_bytes"]
    blocks = bad // 4096
    wr = dict(d, alias_period=3 * G, aliased_sectors=blocks // 2, read_errors=blocks * 4096 // 2 // (4 * MiB))
    check("wrap-around where half the lost data was unreadable files and the rest all misplaced: still wrap-around",
          report.analyse(wr, None)["wrap"], "")
    # Found by the second review: unreadable files must not supply the 1%, five misplaced blocks are no wrap-around
    five = dict(d, tested_bytes=62 * 10**9, bad_bytes=25 * 10**9, read_errors=5960, aliased_sectors=5, alias_period=40 * 10**9,
                first_bad_offset=3 * 10**9, stopped_early=False, planned_bytes=62 * 10**9, existing_bytes=0,
                drive=dict(d["drive"], total=64 * 10**9, partition_length=64 * 10**9, disk_size=64 * 10**9))
    a5 = report.analyse(five, None)
    check("five misplaced blocks among 25 GB of read errors: not wrap-around, no invented size",
          not a5["wrap"] and a5["kind"] != "fake" or a5["usable"] != 40 * 10**9, f"{a5['label']} {a5.get('usable')}")
    check("wrap-around claimed for a loss under 1% of what was tested: no",
          not report.analyse(dict(d, bad_bytes=4096 * 20, aliased_sectors=20, alias_period=3 * G), None)["wrap"], "")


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

    # quick test, the drive refused every write with an error: say so, don't call it silent (V4, V8)
    sz = 31_914_983_424
    refused_r = dict(engine.TestResult(mode="quick", drive={}).to_dict(),
                     drive=dict(letter="Z", total=sz, disk_size=sz, partition_length=sz), completed=True,
                     samples=100, sample_size=65536, checked_samples=100, bad_samples=100, error_samples=100,
                     write_errors=100, writes_refused=True, tested_bytes=100 * 65536, bad_bytes=100 * 65536, cells=["bad"] * 100)
    a_ref = report.analyse(refused_r, None)
    page = report.build_html(refused_r, "Sim", 8)
    check("quick test, every write refused with an error: still 'not saving', and the report says it was refused",
          a_ref["kind"] == "not_saving" and a_ref["refused"] and "Every write was refused" in page
          and "reported a write error every time" in page and "shows it as saved" not in page, a_ref["label"])
    mixed_r = dict(refused_r, writes_refused=False, write_errors=3, read_errors=97)   # not every write refused
    check("...not when only some writes were refused", not report.analyse(mixed_r, None)["refused"]
          and "Every write was refused" not in report.build_html(mixed_r, "Sim", 8))
    silent_r = dict(refused_r, error_samples=0, write_errors=0, writes_refused=False)
    page = report.build_html(silent_r, "Sim", 8)
    check("...but nothing kept without any error keeps the old wording",
          not report.analyse(silent_r, None)["refused"] and "shows it as saved" in page
          and "Every write was refused" not in page)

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
    review_quick_suite(base, L)
    window_suite(base, L)
    second_review_suite(base, L)
    third_review_suite(base, L)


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
    check("card used since: new data kept, rest restored, saved data kept", not ok and engine.pending_backups() and dev.store[used] == b"\x07" * 4096 and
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
    check("silent loss at the end: the verdict box says 'data lost or wrong', not 'errors' (V12)",
          "The data lost or wrong is only at the end" in page and "The errors are" not in page)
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
    engine._remove_any = lambda path, guard=None: (_ for _ in ()).throw(PermissionError(13, "Access is denied", path))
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
    check("unreadable spot that stays unreadable: backup kept", not ok and len(engine.pending_backups()) == 1, msg)
    real_write = dev.write

    def heal(buf, pos, n):                                    # real drives can usually read a spot again once rewritten
        real_write(buf, pos, n)
        if pos == p3:
            dev.unreadable = ()
    dev.write = heal
    ok, msg = engine.restore_backup(engine.pending_backups()[0])
    check("unreadable spot is written back, not skipped", ok and not dev.damaged_sectors(), msg)
    check("unreadable spot: backup removed after restoring", engine.pending_backups() == [])

    # one unreadable block in a spot whose other blocks hold newer data
    dev, meta = kept_backup(base, L)
    for s_ in range(p3 // 4096, (p3 + size) // 4096):
        dev.store[s_] = b"\x07" * 4096
    dev.unreadable = [(p3, p3 + 4096)]
    dev.write = lambda buf, pos, n, w=dev.write: (w(buf, pos, n), pos == p3 and setattr(dev, "unreadable", ()))
    ok, msg = engine.restore_backup(meta)
    check("unreadable block beside newer data: only that block is changed, saved data kept", not ok and
          engine.pending_backups() and
          dev.store[p3 // 4096] == dev.original(p3 // 4096) and
          all(dev.store[s_] == b"\x07" * 4096 for s_ in range(p3 // 4096 + 1, (p3 + size) // 4096)), msg)

    # Planted look-alike: right header (magic + run id + a valid position) but the wrong content
    dev, meta = kept_backup(base, L)
    pat = engine.Pattern(meta["_run_id"], size)
    j = meta["positions"][7]
    fake_blk = pat.block(j, 4096)[:24] + b"\xEE" * (4096 - 24)
    dev.store[(j + 4096) // 4096] = fake_blk
    ok, msg = engine.restore_backup(engine.pending_backups()[0])
    check("look-alike test block is left alone, saved data kept", not ok and engine.pending_backups() and dev.store[(j + 4096) // 4096] == fake_blk, msg)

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
    check("spot garbled after restoring: counted as faulty, saved data kept",
          a["kind"] != "pass" and len(pend) == 1 and r.backup_kept and r.cells[20] == "bad", f"{a['kind']} pend={len(pend)}")
    dev = SimVolume(L)
    dev.flaky = (1 + 256, r0.drive["sample_positions"][20], "ignore")
    r, a, pend = run_quick(base, dev)
    check("spot still holding test data after restoring: backup kept", len(pend) == 1 and r.backup_kept,
          len(pend))
    if pend:
        dev.flaky = None
        ok, msg = engine.restore_backup(pend[0])
        check("spot still holding test data: later restore fixes it", ok and not dev.damaged_sectors(), msg)


def raising(op, at, code, times=10**9):
    """A hook for run_full: this operation fails with this Windows error from this position on."""
    left = [times]

    def hook(o, x):
        if o == op and x >= at and left[0] > 0:
            left[0] -= 1
            raise WinIOError(code, "simulated")
    return hook


def review_full_suite(base):
    """Full-test problems found by the first independent review (1.2.1)."""
    print("Full test: fixes from the 1.2.1 review")
    f = os.path.join(base, "card")
    saved = engine.BUSY_TRIES, engine.BUSY_WAIT
    engine.BUSY_TRIES, engine.BUSY_WAIT = 3, 0.01
    try:
        r, a, _ = run_full(f, "healthy", hook=raising("create", 0, 5))
        check("blocked from the start: no verdict on the drive", a["kind"] == "error" and r.error_kind == "blocked_full", a)
        r, a, _ = run_full(f, "healthy", hook=raising("write", 100 * MiB, 5))
        check("blocked part-way: incomplete, not faulty", a["kind"] == "incomplete" and r.tested_bytes == 100 * MiB and
              r.error_kind == "blocked_full" and not a["bad_so_far"], a["label"])
        r, a, _ = run_full(f, "discard", capacity=60 * MiB, hook=raising("write", 200 * MiB, 5))
        check("blocked part-way on a fake: what was found still counts", a["kind"] == "fake", a["label"])
        r, a, _ = run_full(f, "healthy", hook=raising("open", 128 * MiB, 32))
        check("test file in use throughout: incomplete, not faulty", a["kind"] == "incomplete" and
              r.error_kind == "files_in_use" and not r.bad_bytes, a["label"])
        r, a, _ = run_full(f, "healthy", hook=raising("open", 128 * MiB, 32, times=2))
        check("test file in use for a moment: passes", a["kind"] == "pass", a["label"])
    finally:
        engine.BUSY_TRIES, engine.BUSY_WAIT = saved

    for name, beh in (("healthy", "healthy"), ("a fake with more real memory than that", "discard")):
        r, a, _ = run_full(f, beh, capacity=252 * MiB, hook=raising("write", 152 * MiB, 112))
        html = report.build_html(r.to_dict(), "Sim", None)
        check(f"drive full early ({name}): never a pass", a["kind"] == "incomplete" and r.error_kind == "space_taken" and
              "ran out of space" in html, a["label"])
    short = dict(r.to_dict(), fatal_error=None, completed=True)
    check("less filled than planned, without a reason: never a pass", report.analyse(short, None)["kind"] == "incomplete")

    r, a, _ = run_full(f, "healthy", hook=raising("write", 192 * MiB, 1117))
    html = report.build_html(r.to_dict(), "Sim", None)
    check("write error part-way: faulty, and says only what was measured", a["label"] == "Faulty" and a["write_stop"] and
          "stopped accepting data after" in html and "0.00 GB of" not in html and "not in one block" not in html and
          "can’t tell which" in html, a["label"])
    r, a, _ = run_full(f, "healthy", hook=raising("write", 0, 1117))
    check("every write fails: faulty, report renders", a["kind"] == "faulty" and
          "did not accept any test data" in report.build_html(r.to_dict(), "Sim", None), a["label"])
    r, a, _ = run_full(f, "healthy", hook=raising("write", 192 * MiB, 1117, times=2))
    check("write error that goes away when tried again: passes", a["kind"] == "pass", a["label"])

    r, a, _ = run_full(f, "discard", capacity=FULL_TOTAL - 8 * MiB)
    check("only the last few percent lost: a fault, not fake capacity", a["kind"] == "faulty" and a["end_only"], a["label"])

    # The samples say old data disappeared, but the full read-back finds one bad piece.
    real_run = engine.FullTest._run

    def odd_samples(self):
        D, seen = engine.Handle, {}

        class X(D):
            def read(s_, buf, n):
                x = s_.base + s_.pos
                super().read(buf, n)
                if s_.probe:
                    return
                if n == engine.CHECK_SIZE and x < 600 * MiB:
                    seen[x] = seen.get(x, 0) + 1
                    if seen[x] >= 2:
                        buf.view[:n] = bytes(n)
                elif n != engine.CHECK_SIZE and x == 200 * MiB:
                    buf.view[:n] = bytes(n)
        engine.Handle = X
        return real_run(self)
    engine.FullTest._run = odd_samples
    try:
        r, a, html, _ = run_early(base, "healthy")
    finally:
        engine.FullTest._run = real_run
    check("samples alone never make 'not genuine'", r.stopped_early and not r.displaced and a["kind"] == "faulty", a["label"])

    # tidying up when another drive has taken the letter
    real_verify = engine.FullTest._verify

    def swapped(self, files):
        real_verify(self, files)
        other = dataclasses.replace(self.drive, volume_serial=99)
        engine.winio.get_drive_info = lambda letter: other
    engine.FullTest._verify = swapped
    try:
        r, a, left = run_full(f, "healthy")
    finally:
        engine.FullTest._verify = real_verify
    check("drive swapped before tidying up: the other drive's folder is left alone", engine.TEST_DIR in left and
          any("Another drive is now" in n for n in r.notes), left)

    # tidying up: the card is swapped while a first try to remove the test folder is failing and waiting to be repeated
    real_verify, real_remove = engine.FullTest._verify, engine._remove_any
    seen = {"verified": False, "removes": 0}

    def verified(self, files):
        real_verify(self, files)
        seen["verified"], seen["drive"] = True, self.drive

    def failing_remove(path, *a, **k):
        if seen["verified"] and os.path.basename(os.path.normpath(path)) == engine.TEST_DIR:
            seen["removes"] += 1
            other = dataclasses.replace(seen["drive"], volume_serial=99)
            engine.winio.get_drive_info = lambda letter: other
            raise OSError(32, "simulated: in use")
        return real_remove(path, *a, **k)
    engine.FullTest._verify, engine._remove_any = verified, failing_remove
    try:
        r, a, left = run_full(f, "healthy")
    finally:
        engine.FullTest._verify, engine._remove_any = real_verify, real_remove
    check("drive swapped between tries at removing the test folder: nothing more is deleted", seen["removes"] == 1 and
          any("Another drive is now" in n or "could not be removed" in n for n in r.notes), (seen["removes"], r.notes))

    # compressed folder (NTFS): the test files must not be compressed
    import subprocess
    comp = os.path.join(base, "compressed")
    shutil.rmtree(comp, ignore_errors=True)
    os.makedirs(comp)
    subprocess.run(["compact", "/c", comp], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if os.stat(comp).st_file_attributes & 0x800:
        p = os.path.join(comp, "0000.dat")
        h = winio.Handle(p, write=True, create=True)
        before = os.stat(p).st_file_attributes & 0x800
        winio.no_compression(h, p)
        h.close()
        check("compressed drive: test files are not compressed", before and not os.stat(p).st_file_attributes & 0x800)
    else:
        print("  [--] compressed drive: not checked, this folder's drive can't compress")


def unsafe_name_suite(base):
    """Names on the card must never lead a delete off the card. Only touches folders made here."""
    print("Deleting: unsafe names on the card")
    pc = os.path.abspath(os.path.join(base, "pc"))
    shutil.rmtree(pc, ignore_errors=True)
    os.makedirs(os.path.join(pc, "canary"))
    open(os.path.join(pc, "canary", "file.txt"), "w").close()
    card = os.path.join(pc, "card")
    os.makedirs(os.path.join(card, "normal", "deep"))
    open(os.path.join(card, "normal", "deep", "readonly.txt"), "w").close()
    os.chmod(os.path.join(card, "normal", "deep", "readonly.txt"), 0o444)
    sim, real, here = make_sim_drive(card, MiB), os.listdir, os.getcwd()
    drive = os.path.splitdrive(pc)[0]
    os.chdir(pc)
    try:
        for bad in (drive + "canary", drive + "..\\pc\\canary", "..\\canary", "../canary", pc + "\\canary", "..", ".. ", "x:y"):
            for where in (card, os.path.join(card, "normal", "deep")):
                os.listdir = lambda p=".": real(p) + ([bad] if os.path.abspath(p) == where else [])
                try:
                    engine.wipe_drive(sim)
                    stopped = False
                except engine.UnsafeName:
                    stopped = True
                finally:
                    os.listdir = real
                check(f"name {bad.replace(pc, '<pc>')!r} {'in a folder' if where != card else 'at the top'}: nothing deleted",
                      stopped and os.path.exists("canary/file.txt") and os.path.exists("card/normal/deep/readonly.txt"))
        engine.wipe_drive(sim)
        check("normal names: everything is deleted, also read-only files", real(card) == [])
    finally:
        os.chdir(here)


def review_quick_suite(base, L):
    """Quick-test and restore problems found by the first independent review (1.2.1)."""
    print("Quick test: fixes from the 1.2.1 review")
    size = engine.QUICK_SAMPLE_SIZE
    saved_retry_wait = engine.RETRY_WAIT
    engine.RETRY_WAIT = 0.01                  # the pauses between tries are real time: keep the suite fast

    # the drive stops storing anything (silently) before the later restore
    dev, meta = kept_backup(base, L)
    dev.behaviour = "readonly"
    ok, msg = engine.restore_backup(meta)
    check("restore that isn't stored: says so and keeps the saved data", not ok and len(engine.pending_backups()) == 1, msg)
    dev.behaviour = "healthy"
    ok, msg = engine.restore_backup(engine.pending_backups()[0])
    check("...and works once the drive stores data again", ok and not dev.damaged_sectors() and not engine.pending_backups(), msg)

    # a spot with newer data gives a read error the second time
    for times in (1, 10**9):
        dev, meta = kept_backup(base, L)
        p = meta["positions"][5]
        dev.store[p // 4096] = b"\x07" * 4096
        real_read, n = dev.read, {"v": 0}

        def read(buf, pos, k):
            if pos == p and k == size:
                n["v"] += 1
                if 2 <= n["v"] < 2 + times:
                    raise WinIOError(1117, "simulated")
            return real_read(buf, pos, k)
        dev.read = read
        engine.restore_backup(meta)
        check(f"read error while restoring ({'once' if times == 1 else 'every time'}): newer data is never overwritten",
              dev.store[p // 4096] == b"\x07" * 4096)

    # spots that couldn't be read when saving are left alone by a later restore too
    r0, _, _ = run_quick(base, SimVolume(L))
    p = r0.drive["sample_positions"][7]
    dev = SimVolume(L, unreadable=[(p, p + size)])
    dev.deny_after_writes = 1 + 255 + 10
    run_quick(base, dev)
    dev.deny_after_writes, dev.unreadable = None, ()
    ok, msg = engine.restore_backup(engine.pending_backups()[0])
    check("spot unreadable when saving: never written, also not later", ok and not dev.damaged_sectors() and
          p // 4096 not in dev.store, msg)

    # one silent misread, on the first or the second read of a spot
    for which in (1, 2):
        dev = SimVolume(L)
        real_read, n = dev.read, {"v": 0}

        def misread(buf, pos, k):
            real_read(buf, pos, k)
            if pos == p and k == size:
                n["v"] += 1
                if n["v"] == which:
                    buf.view[8192] ^= 1
        dev.read = misread
        r, a, pend = run_quick(base, dev)
        check(f"one misread while saving (read {which}): the drive keeps its real data", a["kind"] == "pass" and
              not dev.damaged_sectors() and not pend, f"{a['label']} damaged={len(dev.damaged_sectors())}")
    dev = SimVolume(L)
    real_read = dev.read

    def unstable(buf, pos, k):
        real_read(buf, pos, k)
        if pos == p and k == size:
            buf.view[8192:8200] = os.urandom(8)
    dev.read = unstable
    r, a, pend = run_quick(base, dev)
    check("a block that reads differently every time: that spot is never written", a["kind"] == "faulty" and
          p // 4096 not in dev.store and not dev.damaged_sectors(), a["label"])

    # wrap-around fakes whose size isn't a power of two
    for real, claimed in ((7.3e9, 64e9), (3.9e9, 128e9), (4 * GiB, 2048 * GiB), (7.5 * GiB, 64 * GiB), (29 * GiB, 128 * GiB)):
        real, claimed = int(real) // 4096 * 4096, int(claimed) // 4096 * 4096
        dev = SimVolume(claimed, "wrap", capacity=real)
        r, a, pend = run_quick(base, dev)
        check(f"wrap-around, {real / 1e9:.1f} GB sold as {claimed / 1e9:.0f} GB: real size exact, data back",
              a["kind"] == "fake" and r.alias_period == real and not dev.damaged_sectors() and not pend, r.alias_period)

    # write errors must show three times at every spot, however many spots have failed for good already (V10)
    dev = SimVolume(L)
    rr, ww = dev.read, dev.write
    tries, checking = {}, [False]

    def noting_read(buf, pos, k):
        checking[0] = checking[0] or dev.writes_seen      # the first read after the writes: the writing is over
        rr(buf, pos, k)

    def failing_write(buf, pos, k):
        if k == size:
            dev.writes_seen = True
            if pos > L // 2 and not pos // size % 2:
                if not checking[0]:                       # only the tries of the writing phase, not the restoring
                    tries[pos] = tries.get(pos, 0) + 1
                raise WinIOError(1117, "simulated")
        ww(buf, pos, k)
    dev.writes_seen = dev.restoring = False
    dev.read, dev.write = noting_read, failing_write
    r, a, _ = run_quick(base, dev)
    check("quick test: a failing write is tried three times at every spot, also after four lasting write errors",
          bool(tries) and set(tries.values()) == {3}, sorted(set(tries.values())))

    # Found by the 1.2.3 review: the restore must try as often as the test writes (three times at every spot), also
    # after four spots refused their data, or a flaky drive keeps the user's data off the drive.
    dev = SimVolume(L)
    ww, rr = dev.write, dev.read
    seen, att, phase = [], {}, {"restoring": False}

    def noting_read2(buf, pos, k):
        phase["restoring"] = phase["restoring"] or (dev.writes_seen2 and k == size)
        rr(buf, pos, k)

    def flaky_write(buf, pos, k):
        if k == size:
            dev.writes_seen2 = True
            if not phase["restoring"]:
                seen.append(pos)
            else:
                dead = sorted(set(seen))[-4:]
                att[pos] = att.get(pos, 0) + 1
                if pos in dead or att[pos] == 1:         # the top four never take it back; the rest only on the second try
                    raise WinIOError(1117, "simulated")
        ww(buf, pos, k)
    dev.writes_seen2 = False
    dev.read, dev.write = noting_read2, flaky_write
    r, a, pend = run_quick(base, dev)
    dead = sorted(set(seen))[-4:]
    stray = [q for q in dev.damaged_sectors() if not any(d <= q * 4096 < d + size for d in dead)]
    check("restore: a flaky drive (second try works) gets every spot back except the four that never take data",
          bool(seen) and len(dead) == 4 and not stray, f"{len(stray)} damaged sectors outside the dead spots")

    # half the failures are write errors, half read errors, all above one point
    dev = SimVolume(L)
    rr, ww = dev.read, dev.write

    def bad_read(buf, pos, k):
        if dev.writes_seen and pos > L // 2 and pos // size % 2:
            raise WinIOError(1117, "simulated")
        rr(buf, pos, k)

    def bad_write(buf, pos, k):
        if k == size and not dev.restoring:
            dev.writes_seen = True
            if pos > L // 2 and not pos // size % 2:
                raise WinIOError(1117, "simulated")
        ww(buf, pos, k)
    dev.writes_seen = dev.restoring = False
    dev.read, dev.write = bad_read, bad_write
    r, a, _ = run_quick(base, dev)
    check("mixed read and write errors above one point: 'faulty, possibly fake'", a["label"] == "Faulty, possibly fake" and
          r.read_errors and r.write_errors and r.error_samples == r.bad_samples,
          f"{a['label']} r={r.read_errors} w={r.write_errors} e={r.error_samples} b={r.bad_samples}")
    mixed = dict(r.to_dict(), error_samples=100, read_errors=50, write_errors=50, bad_samples=156,
                 cells=["good"] * 100 + ["bad"] * 156)
    check("...also when neither kind is the majority", report.analyse(mixed, None)["kind"] == "faulty")

    # every test write refused with an error (also with an unreadable spot): the report says so
    for label, unreadable in (("", ()), (", one spot unreadable", [(L // 2, L // 2 + 40 * MiB)])):
        dev = SimVolume(L, unreadable=unreadable)
        ww2 = dev.write

        def refuse(buf, pos, k, ww2=ww2):
            if k == size:
                raise WinIOError(1117, "simulated")
            ww2(buf, pos, k)
        dev.write = refuse
        r, a, _ = run_quick(base, dev)
        page = report.build_html(r.to_dict(), "Sim", 8)
        check(f"every test write refused with an error{label}: 'not saving', and the report says it was refused",
              a["kind"] == "not_saving" and r.writes_refused and a["refused"] and "Every write was refused" in page
              and "shows it as saved" not in page, f"{a['kind']} {r.writes_refused}")
    dev = SimVolume(L)
    ww2 = dev.write

    def refuse_half(buf, pos, k):
        if k == size and pos > L // 2:
            raise WinIOError(1117, "simulated")
        ww2(buf, pos, k)
    dev.write = refuse_half
    r, a, _ = run_quick(base, dev)
    check("only the upper half of the writes refused: not 'every write refused'",
          not r.writes_refused and not a["refused"], f"{a['kind']} {r.writes_refused}")

    # spots with a reported write error are not "silently lost": no 'possibly fake' from them (quick test)
    spread = ["bad" if i % 5 < 2 else "good" for i in range(100)]      # 40 bad spots, not one fake-like block
    size_ok = 31_914_983_424      # not a round size, so 'possibly fake' can only come from big_loss
    werr = dict(r.to_dict(), drive=dict(r.drive, disk_size=size_ok, total=size_ok, partition_length=size_ok),
                completed=True, error_samples=40, read_errors=0, write_errors=40, unsteady_samples=0,
                bad_samples=40, checked_samples=100, cells=spread, cancelled=False, disconnected=False,
                fatal_error=None, stopped_early=False)
    a_w = report.analyse(werr, None)
    check("many write errors in a quick test: plain 'Faulty', nothing 'silently lost'",
          a_w["label"] == "Faulty" and not a_w["big_loss"] and not a_w["maybe_fake"],
          f"{a_w['label']} big_loss={a_w['big_loss']}")
    a_s = report.analyse(dict(werr, error_samples=0, write_errors=0), None)
    check("...but the same share lost silently still reads 'Faulty, possibly fake'",
          a_s["label"] == "Faulty, possibly fake" and a_s["big_loss"], a_s["label"])
    a_m = report.analyse(dict(werr, error_samples=30, write_errors=30), None)
    check("...and 10 silent losses next to 30 write errors (14% of the rest) stay below the 25% line",
          not a_m["big_loss"] and a_m["label"] == "Faulty", f"{a_m['label']} {a_m['big_loss']}")
    a_old = report.analyse({k: v for k, v in werr.items() if k != "error_samples"}, None)
    check("...also for results saved before 1.2.2 (no error_samples)",
          a_old["label"] == "Faulty" and not a_old["big_loss"], a_old["label"])

    # locking: the drive is dismounted only once it is locked, and never forced
    real_handle, calls = engine.Handle, []

    class Vol:
        deny = False

        def __init__(self, *a, **k):
            pass

        def ioctl(self, code, *a):
            calls.append(code)
            if self.deny and code == winio.FSCTL_LOCK_VOLUME:
                raise WinIOError(5, "in use")
            return struct.pack("<q", L) if code == winio.IOCTL_DISK_GET_LENGTH_INFO else b""

        def close(self):
            calls.append("close")
    engine.Handle = Vol
    try:
        REAL_LOCK("Z")
        order = calls.index(winio.FSCTL_LOCK_VOLUME) < calls.index(winio.FSCTL_DISMOUNT_VOLUME)
        calls.clear()
        Vol.deny = True
        try:
            REAL_LOCK("Z")
            refused = False
        except engine.CardInUse:
            refused = True
    finally:
        engine.Handle = real_handle
    check("drive in use: never dismounted", order and refused and winio.FSCTL_DISMOUNT_VOLUME not in calls and
          calls[-1] == "close")
    engine.RETRY_WAIT = saved_retry_wait


def window_suite(base, L):
    """The window's decisions about saved data, without opening a window."""
    print("Window: saved data and errors")
    import queue
    from types import SimpleNamespace as NS
    from flashtester import app
    asked, real = [], app.messagebox
    answers = {"first": False, "second": False}
    app.messagebox = NS(askyesnocancel=lambda *a, **k: asked.append("offer") or answers["first"],
                        askyesno=lambda *a, **k: asked.append(k.get("default")) or answers["second"],
                        showinfo=lambda *a, **k: asked.append("info"), showwarning=lambda *a, **k: None)
    try:
        dev, meta = kept_backup(base, L)
        me = NS(refresh_drives=lambda: None, _start_restore=lambda m: asked.append("restore"))
        app.App._offer_backups(me)
        check("'No' to putting data back: asks again (default No), and then keeps it", asked == ["offer", "no"] and
              len(engine.pending_backups()) == 1, asked)
        answers["first"] = None
        app.App._offer_backups(me)
        check("'Cancel': kept", len(engine.pending_backups()) == 1)
        d = winio.DriveInfo(letter="Y", partition_length=L, volume_serial=7)
        saved = dict(meta, serial="", volume_serial=7)
        real_pending, engine.pending_backups = engine.pending_backups, lambda: [saved]
        try:
            check("same drive at another letter without a device serial: still blocked", app.App._pending_for(me, d) and
                  not app.App._pending_for(me, dataclasses.replace(d, volume_serial=8)))
        finally:
            engine.pending_backups = real_pending
        answers.update(first=False, second=True)
        app.App._offer_backups(me)
        check("deleted only after the second question", engine.pending_backups() == [])

        me = NS(events=queue.Queue(), _fit_height=lambda: None, closing=False, n=0,
                detail_lbl=NS(config=lambda **k: None))
        me.after = lambda ms, fn: setattr(me, "n", me.n + 1)
        me._pump = None

        def fail():
            raise OSError("simulated")
        me._on_finished = fail
        me.events.put(("finished", {}))
        app.App._pump(me)
        check("an error while showing a result doesn't freeze the window", me.n == 1)
    finally:
        app.messagebox = real


def second_review_suite(base, L):
    """Problems found by the second independent review, after the first fixes."""
    print("Fixes from the second review")
    import queue
    from types import SimpleNamespace as NS
    from flashtester import app
    f = os.path.join(base, "card")
    size = engine.QUICK_SAMPLE_SIZE
    saved_lock, saved_wait = engine._LockedVolume, (engine.BUSY_TRIES, engine.BUSY_WAIT, engine.RETRY_WAIT)
    engine.BUSY_TRIES, engine.BUSY_WAIT, engine.RETRY_WAIT = 3, 0.01, 0.01

    # ---- quick test: saved data is kept whenever a spot doesn't hold its original data
    r0, _, _ = run_quick(base, SimVolume(L))
    pos = r0.drive["sample_positions"]
    dev = SimVolume(L)
    dev.flaky = (1, pos[20], "garble")                         # corrupts every write, also the one that restores
    r, a, pend = run_quick(base, dev)
    check("failed spot that doesn't take its data back: saved data kept, and the report says so first",
          a["kind"] == "faulty" and len(pend) == 1 and r.backup_kept and r.restore_problems == 1, f"{a['label']} {len(pend)}")
    engine.discard_backup(pend[0])

    dev = SimVolume(L)
    rr, ww, other = dev.read, dev.write, {"on": False, "n": 0}

    def swapped_read(buf, p, n):
        if other["on"]:
            buf.view[:n] = b"\x31" * n
        else:
            rr(buf, p, n)

    def swapped_write(buf, p, n):
        other["n"] += other["on"]
        ww(buf, p, n)
    dev.read, dev.write = swapped_read, swapped_write
    real_probe = engine.QuickTest._probe_wraparound
    engine.QuickTest._probe_wraparound = lambda *x: other.update(on=True)
    try:
        r, a, pend = run_quick(base, dev)
    finally:
        engine.QuickTest._probe_wraparound = real_probe
    check("another card by the time the data is put back: nothing is written to it", other["n"] == 0 and len(pend) == 1 and
          r.backup_kept, f"writes={other['n']} pend={len(pend)}")
    engine.discard_backup(pend[0])

    # a block of which Windows rewrote one 512-byte piece after the test was interrupted
    dev, meta = kept_backup(base, L)
    s = meta["positions"][5] // 4096
    dev.store[s] = dev.store[s][:512] + b"\x07" * 512 + dev.store[s][1024:]
    ok, msg = engine.restore_backup(meta)
    want = dev.original(s)
    check("part of a test block written over since: only that part is kept, and so is the saved data",
          dev.store[s] == want[:512] + b"\x07" * 512 + want[1024:] and not ok and len(engine.pending_backups()) == 1, msg)
    engine.discard_backup(meta)

    # highest spot first, so that a wrap-around fake ends up with its real data
    dev, order = SimVolume(L), []
    ww1 = dev.write
    dev.write = lambda buf, p, n: (order.append(p), ww1(buf, p, n))
    run_quick(base, dev)
    check("data is put back from the highest spot to the lowest", order[-256:] == sorted(pos, reverse=True))

    # ---- quick test: reading
    def reading(change, **kw):
        d = SimVolume(L, **kw)
        plain = d.read
        d.plain, d.seen = plain, {}

        def read(buf, p, n):
            plain(buf, p, n)
            d.seen[p, n] = d.seen.get((p, n), 0) + 1
            change(d, buf, p, n, d.seen[p, n])
        d.read = read
        return d

    def one_block(d, buf, p, n, k):
        if n == 4096 and p == pos[0] and k == 1:
            buf.view[100] ^= 1
    dev = reading(one_block)
    r, a, pend = run_quick(base, dev)
    check("misread before the write check: never written to the drive", not dev.damaged_sectors() and a["kind"] == "pass", a["label"])

    def flips(d, buf, p, n, k):
        if p == pos[7] and n == size and p // 4096 not in d.store:
            for s_ in range(0, n, 4096):
                buf.view[s_ + 100 + k] ^= 1
    dev = reading(flips)
    r, a, pend = run_quick(base, dev)
    check("a spot with a few wrong bits on every read: never written, not taken for missing memory",
          pos[7] // 4096 not in dev.store and a["kind"] == "faulty" and not dev.damaged_sectors(), a["label"])

    cache = {}

    def cached(d, buf, p, n, k):                               # a reader that repeats its last read from memory
        if n != size:
            return
        if cache.get("p") == p and not cache.get("w"):
            buf.view[:n] = cache["d"]
        elif p == pos[7] and k == 2:
            buf.view[8192] ^= 1
        cache.update(p=p, d=bytes(buf.view[:n]), w=False)
    dev = reading(cached)
    ww2 = dev.write
    dev.write = lambda buf, p, n: (cache.update(w=True), ww2(buf, p, n))
    r, a, pend = run_quick(base, dev)
    check("misread repeated by the card reader's memory: the drive keeps its real data", not dev.damaged_sectors() and
          a["kind"] == "pass", f"{a['label']} {len(dev.damaged_sectors())}")

    def glitch(spots, code=0):
        def change(d, buf, p, n, k):
            if n == size and p in spots and k == 3:            # the first read after writing
                if code:
                    raise WinIOError(code, "simulated")
                buf.view[8192] ^= 1
        return change
    for name, code in (("wrong", 0), ("failed", 1117)):
        r, a, pend = run_quick(base, reading(glitch({pos[9]}, code)))
        check(f"quick test: one {name} read that is right the second time: passes, with a note", a["kind"] == "pass" and
              r.rereads == 1 and any("correctly when tried again" in n for n in r.notes), a["label"])
    dev = reading(glitch(set(pos[10:14])))
    r, a, pend = run_quick(base, dev)
    check("quick test: several such reads: no clear result, data back", a["kind"] == "incomplete" and not pend and
          not dev.damaged_sectors(), a["label"])
    r, a, pend = run_quick(base, reading(lambda d, buf, p, n, k: glitch({pos[9]}, 5)(d, buf, p, n, k)))
    check("quick test: reading blocked part-way: no verdict on the drive", a["kind"] in ("error", "incomplete") and
          r.error_kind == "blocked" and not r.bad_bytes, a["label"])

    # one misplaced block, at a place the wrap-around check looks at
    run = {}
    real_run = engine.QuickTest._run

    def remember(self):
        run["pat"] = engine.Pattern(self.run_id, size)
        return real_run(self)
    engine.QuickTest._run = remember
    y = pos[200]
    c = y % (1 << 30)

    def misplaced(d, buf, p, n, k):
        if n == 4096 and p == c:
            run["pat"].fill(buf, y, 4096)
    try:
        r, a, pend = run_quick(base, reading(misplaced))
    finally:
        engine.QuickTest._run = real_run
    check("quick test: one misplaced block is a fault, not wrap-around", a["kind"] == "faulty" and not a["wrap"], a["label"])

    # ---- saved data that can't be opened just now
    dev, meta = kept_backup(base, L)
    asked, real_box = [], app.messagebox
    app.messagebox = NS(showinfo=lambda *x, **k: asked.append("info"), askyesno=lambda *x, **k: asked.append(k.get("default")) or True,
                        askyesnocancel=lambda *x, **k: asked.append("offer"), showwarning=lambda *x, **k: asked.append("warning"))
    me = NS(refresh_drives=lambda: None, _start_restore=lambda m: None)

    def locked_open(path, *x, **k):
        if str(path).endswith(".json"):
            raise PermissionError(13, "in use")
        return open(path, *x, **k)
    engine.open = locked_open
    try:
        app.App._offer_backups(me)
        blocked = app.App._pending_for(me, winio.DriveInfo(letter="Q"))
    finally:
        del engine.open
    check("saved data in use by another program: not offered for deletion, kept", asked == ["info"] and blocked and
          engine.pending_backups()[0]["_valid"], asked)
    with open(meta["_json"], "w") as fh:
        fh.write("{")
    asked.clear()
    app.App._offer_backups(me)
    check("damaged saved data: deleting it isn't the default", asked == ["no"], asked)

    # ---- the questions before a full test
    started = []
    real_thread, real_awake, real_full = app.threading.Thread, app.keep_awake, engine.FullTest
    app.threading = NS(Thread=lambda **k: NS(start=lambda: None))
    app.keep_awake = lambda on: None
    engine.FullTest = lambda d, e, c_, wipe_first: started.append(wipe_first)
    var = lambda v: NS(get=lambda: v)
    lab = NS(config=lambda **k: None, pack_forget=lambda: None)

    def press(drive, wipe, answers):
        asked.clear()
        started.clear()
        app.messagebox.askyesno = lambda t_, text, **k: (asked.append((text, k.get("default"))), answers[len(asked) - 1])[1]
        winio.get_drive_info = lambda letter: drive
        winio.is_testable_removable = lambda letter: True
        me_ = NS(busy=lambda: False, _offering=False, selected_drive=lambda: drive, capacity=var(""), _claimed=lambda: None,
                 drive_problem=lambda d: None, drive_caution=lambda d: None, mode=var("full"), wipe=var(wipe),
                 _pending_for=lambda d: False, refresh_drives=lambda: None, cancel=threading.Event(), _draw_map=lambda: None,
                 verdict_lbl=lab, report_btn=lab, phase_lbl=lab, _set_inputs=lambda on: None, brand=var(""), events=queue.Queue())
        app.App.start(me_)
        return list(started)
    files = winio.DriveInfo(letter="Q", entries=["DCIM"], total=10**9)
    try:
        check("full test on a drive with files: says to copy them first", press(files, False, [True]) == [False] and
              "FIRST COPY" in asked[0][0])
        check("delete all files: asked twice, and No is the default", press(files, True, [True, True]) == [True] and
              len(asked) == 2 and "PERMANENTLY DELETED" in asked[0][0] and asked[1][1] == "no", asked)
        check("...No to the second question: nothing starts", press(files, True, [True, False]) == [])
        unknown = dataclasses.replace(files, entries=[], listed=False)
        check("files can't be listed: still asked twice", press(unknown, True, [True, True]) == [True] and len(asked) == 2)
        check("empty drive: nothing to delete", press(dataclasses.replace(files, entries=[]), True, [True]) == [False])
    finally:
        app.threading, app.keep_awake, engine.FullTest, app.messagebox = threading, real_awake, real_full, real_box
    cap = lambda t_: app.App._claimed(NS(capacity=var(t_)))
    check("capacity: 1,000 is a thousand and 1,5 is one and a half", (cap("1,000"), cap("1.000 GB"), cap("1,5"), cap("128"),
          cap("0.5")) == (1000, 1000, 1.5, 128, 0.5))

    # ---- deleting all files
    def wiping(when, then):
        """Run a full test with 'delete all files' on 20 folders; call then() once `when` of them are gone."""
        shutil.rmtree(f, ignore_errors=True)
        for i in range(20):
            os.makedirs(os.path.join(f, f"d{i:02d}", "sub"))
        sim, cancel = make_sim_drive(f, 64 * MiB), threading.Event()
        winio.get_drive_info, winio.is_testable_removable = lambda letter: sim, lambda letter: True
        winio.device_present = lambda letter: True
        winio.app_drive_letters = lambda: {"C"}
        real_rmdir = engine.os.rmdir

        def rmdir(p):
            real_rmdir(p)
            if len(os.listdir(f)) == 20 - when and os.path.dirname(p) == f:
                then(sim, cancel)
        engine.os.rmdir = rmdir
        try:
            return engine.FullTest(sim, lambda *x, **k: None, cancel, wipe_first=True).run(), len(os.listdir(f))
        finally:
            engine.os.rmdir = real_rmdir
    engine._LockedVolume = lambda letter, write=True: NS(close=lambda: None)
    r, left = wiping(5, lambda sim, cancel: cancel.set())
    check("cancel while deleting: stops at once, and says some files are gone", r.cancelled and left == 15 and
          "still on the drive" in report.build_html(r.to_dict()), left)
    real_guard = engine.FullTest._guard
    engine.FullTest._guard = lambda self, always=False: real_guard(self, True)

    def swap(sim, cancel):
        winio.get_drive_info = lambda letter: dataclasses.replace(sim, volume_serial=99)
    r, left = wiping(5, swap)
    check("drive swapped while deleting: stops, the other drive isn't touched or filled", left == 15 and not r.tested_bytes and
          "Another drive" in (r.fatal_error or ""), f"{left} {r.fatal_error}")
    engine.FullTest._guard = real_guard
    real_lstat = os.lstat
    victim = os.path.join(base, "victim2")
    shutil.rmtree(victim, ignore_errors=True)
    os.makedirs(victim)
    open(os.path.join(victim, "keep.txt"), "w").close()
    shutil.rmtree(f, ignore_errors=True)
    os.makedirs(f)
    link = os.path.join(f, "link")
    make_junction(link, victim)

    def lstat(p, *x, **k):
        if str(p) == link:
            raise OSError(1117, "simulated")
        return real_lstat(p, *x, **k)
    engine.os.lstat = lstat
    try:
        engine._remove_any(link)
        stopped = False
    except OSError:
        stopped = True
    finally:
        engine.os.lstat = real_lstat
    check("can't tell if something is a link: not followed, not deleted", stopped and os.listdir(victim) == ["keep.txt"])
    os.rmdir(link)

    # ---- full test: reading back
    def full_reads(change, runner):
        """Run a full test whose handle calls change(position, count) before each read of test data."""
        real, seen = engine.FullTest._run, {}

        def run_(self):
            D = engine.Handle
            pat = engine.Pattern(self.run_id, engine.FULL_CHUNK)

            class X(D):
                def read(s_, buf, n):
                    x = s_.base + s_.pos
                    if s_.probe or n != engine.FULL_CHUNK:
                        return super().read(buf, n)
                    seen[x] = seen.get(x, 0) + 1
                    act = change(x, seen[x])
                    if isinstance(act, int) and act:
                        raise WinIOError(act, "simulated")
                    super().read(buf, n)
                    if act:
                        act(pat, buf, n)
            engine.Handle = X
            return real(self)
        engine.FullTest._run = run_
        try:
            return runner()
        finally:
            engine.FullTest._run = real
    healthy = lambda: run_full(f, "healthy")
    flip = lambda pat, buf, n: buf.view.__setitem__(8192, buf.view[8192] ^ 1)
    for name, act in (("wrong", flip), ("failed", 1117)):
        r, a, _ = full_reads(lambda x, k: act if x == 128 * MiB and k == 1 else 0, healthy)
        check(f"full test: one {name} read that is right the second time: passes, with a note", a["kind"] == "pass" and
              r.rereads == 1 and any("correctly when tried again" in n for n in r.notes), a["label"])
        r, a, _ = full_reads(lambda x, k: act if x == 128 * MiB else 0, healthy)
        check(f"...{name} every time: faulty", a["kind"] == "faulty", a["label"])
    r, a, _ = full_reads(lambda x, k: flip if x < 64 * MiB and k == 1 else 0, healthy)
    check("full test: many such reads: no clear result", a["kind"] == "incomplete" and not r.bad_bytes, a["label"])
    for code, kind in ((33, "files_in_use"), (5, "blocked_full")):
        r, a, _ = full_reads(lambda x, k: code if x >= 128 * MiB else 0, healthy)
        check(f"full test: reading blocked by another program (error {code}): not the drive's fault",
              a["kind"] == "incomplete" and r.error_kind == kind and not r.bad_bytes, a["label"])
    r, a, _ = full_reads(lambda x, k: 33 if x == 128 * MiB and k < 3 else 0, healthy)
    check("...for a moment: passes", a["kind"] == "pass", a["label"])
    engine._LockedVolume = saved_lock
    r, a, html, _ = full_reads(lambda x, k: (lambda pat, buf, n: pat.fill(buf, x + 512 * MiB, n)) if x == GiB else 0,
                               lambda: run_early(base, "healthy"))
    check("full test: one misplaced piece is a fault, not wrap-around", a["label"] == "Faulty" and not a["wrap"] and
          r.alias_period, a["label"])

    r, a, _ = run_full(f, "healthy", hook=raising("write", 100 * MiB, 19))
    check("drive makes itself write-protected part-way: faulty, and what was written is checked", a["kind"] == "faulty" and
          a["write_stop"] and r.tested_bytes == 100 * MiB, f"{a['label']} {r.tested_bytes}")
    r, a, _ = run_full(f, "healthy", hook=raising("write", 0, 19))
    check("write-protected from the start: not tested", a["kind"] == "error" and "write-protected" in r.fatal_error, a["label"])
    r, a, left = run_full(f, "disconnect")
    check("unplugged: says the test folder may still be there", any(engine.TEST_DIR in n for n in r.notes), r.notes)
    r, a, html, _ = run_early(base, "discard", capacity=64 * MiB, cursor=2 * GiB, in_use=True)
    check("small fake, test data not at the start: 'possibly fake', not 'not saving data'",
          a["label"] == "Faulty, possibly fake", a["label"])
    engine.BUSY_TRIES, engine.BUSY_WAIT, engine.RETRY_WAIT = saved_wait

    # ---- verdicts
    d = dict(letter="Z", total=32 * 10**9, disk_size=32 * 10**9, partition_length=32 * 10**9)
    ok_ = dict(engine.TestResult(mode="full", drive={}).to_dict(), drive=d, completed=True, cells=["good"] * 128)
    tiny = dict(ok_, existing_bytes=30 * 10**9, planned_bytes=19 * 10**8, tested_bytes=19 * 10**8, first_bad_offset=18 * 10**8,
                bad_bytes=10**8)
    check("nearly full drive that loses 0.3% of itself: a fault, not fake capacity", report.analyse(tiny, None)["kind"] == "faulty" and
          "a few percent of the drive" in report.build_html(tiny), report.analyse(tiny, None)["label"])
    small_fs = dict(ok_, drive=dict(d, total=512 * 10**6), planned_bytes=45 * 10**7, tested_bytes=45 * 10**7)
    page = report.build_html(small_fs)
    check("file system much smaller than the drive: only 'passed for the part tested'",
          report.analyse(small_fs, None)["kind"] == "partial_pass" and "0.51 GB of the 32.00 GB" in page)
    check("...and the window warns first", winio.DriveInfo(letter="Z", total=512 * 10**6, disk_size=32 * 10**9,
                                                             partition_length=32 * 10**9).partly_covered)

    # ---- text from the drive and the user
    nasty = dict(ok_, drive=dict(d, vendor="<b>v", product="<script>p", label="<i>l"), notes=["<img src=x>"],
                 tested_bytes=31 * 10**9, planned_bytes=31 * 10**9)
    page = report.build_html(nasty, "<u>brand", None)
    check("text from the drive and the user is escaped", not any(t_ in page for t_ in ("<b>v", "<script", "<i>l", "<img", "<u>brand")))
    out = os.path.join(base, "private")
    shutil.rmtree(out, ignore_errors=True)
    real_pdf, report.html_to_pdf = report.html_to_pdf, lambda h, p: False
    try:
        report.save_report(dict(nasty, started="2026-12-06T10:00:00", drive=dict(d, label="MYNAME", volume_serial=987654321,
                                serial="SECRET")), "", None, folder=out)
    finally:
        report.html_to_pdf = real_pdf
    raw = "".join(open(os.path.join(out, "Raw data", n), encoding="utf-8").read() for n in os.listdir(os.path.join(out, "Raw data")))
    check("raw data leaves out the label and both serials", raw and not any(t_ in raw for t_ in ("MYNAME", "987654321", "SECRET")))

    # ---- administrator
    shown, real_admin, real_alert = [], winio.is_admin, app._alert
    winio.is_admin, app._alert = lambda: True, shown.append
    try:
        app.main([])
    finally:
        winio.is_admin, app._alert = real_admin, real_alert
    check("started as administrator: refuses", len(shown) == 1 and "not as administrator" in shown[0])


def third_review_suite(base, L):
    """Problems found by the third independent review, after the second fixes."""
    print("Fixes from the third review")
    f = os.path.join(base, "card")
    saved_lock, saved_wait = engine._LockedVolume, (engine.BUSY_TRIES, engine.BUSY_WAIT, engine.RETRY_WAIT)
    engine.BUSY_TRIES, engine.BUSY_WAIT, engine.RETRY_WAIT = 3, 0.01, 0.01
    r0, _, _ = run_quick(base, SimVolume(L))
    pos, size = r0.drive["sample_positions"], engine.QUICK_SAMPLE_SIZE

    def acting(before=None, after=None, **kw):
        """A drive that calls before(d, op, p, n, k) (may raise) and after(d, buf, p, n, k) (may change what was read).
        k counts reads or writes of that place."""
        d = SimVolume(L, **kw)
        rd, wr, seen = d.read, d.write, {}
        d.total = 0                                            # writes so far

        def count(op, p, n):
            seen[op, p, n] = seen.get((op, p, n), 0) + 1
            return seen[op, p, n]

        def read(buf, p, n):
            k = count("read", p, n)
            if before:
                before(d, "read", p, n, k)
            rd(buf, p, n)
            if after:
                after(d, buf, p, n, k)

        def write(buf, p, n):
            k = count("write", p, n)
            d.total += 1
            if before:
                before(d, "write", p, n, k)
            wr(buf, p, n)
        d.read, d.write = read, write
        return d

    def once(op, p0, k0, code=1117):
        def before(d, o, p, n, k):
            if o == op and p == p0 and k == k0 and n == size:
                raise WinIOError(code, "simulated")
        return before

    # ---- one glitch must not condemn a drive, wherever it happens
    for what, op, k in (("saving", "read", 1), ("reading again", "read", 2), ("writing", "write", 1)):
        dev = acting(once(op, pos[9], k))
        r, a, pend = run_quick(base, dev)
        check(f"quick test: one error while {what}, fine when tried again: passes, with a note", a["kind"] == "pass" and
              any("tried again" in n for n in r.notes) and not pend and not dev.damaged_sectors(), f"{a['label']} {r.notes}")
    dev = acting(lambda d, o, p, n, k: once("write", pos[9], k)(d, o, p, n, k) if d.total < 300 else None)
    r, a, pend = run_quick(base, dev)
    check("...writing fails every time: faulty", a["kind"] == "faulty" and r.write_errors == 1, a["label"])
    for op in ("open", "create"):
        r, a, _ = run_full(f, "healthy", hook=raising(op, 128 * MiB, 1117, times=1))
        check(f"full test: one error where a test file fails to {op}: passes", a["kind"] == "pass", a["label"])
        r, a, _ = run_full(f, "healthy", hook=raising(op, 128 * MiB, 1117))
        check("...every time: faulty", a["kind"] == "faulty", a["label"])

    # ---- the write check is also a write
    dev = SimVolume(L)
    dev.flaky = (0, pos[0], "garble")
    r, a, pend = run_quick(base, dev, cancel_phase="Writing")
    check("write check stored garbage, then cancelled: saved data kept", dev.damaged_sectors() and len(pend) == 1, len(pend))
    if pend:
        dev.flaky = None
        ok, msg = engine.restore_backup(pend[0])
        check("...and put back later once the drive works again", ok and not dev.damaged_sectors(), msg)

    # ---- saved data for a corrupted spot can be put back later
    dev = SimVolume(L)
    dev.flaky = (1, pos[20], "garble")
    r, a, pend = run_quick(base, dev)
    dev.flaky = None
    ok, msg = engine.restore_backup(pend[0])
    check("corrupted spot: put back once the drive works again", ok and not dev.damaged_sectors() and
          not engine.pending_backups(), msg)
    for m in engine.pending_backups():
        engine.discard_backup(m)
    dev = SimVolume(L)
    dev.flaky = (1, pos[20], "garble")
    r, a, pend = run_quick(base, dev)
    dev.flaky = None
    new = b"new file" * 512                                    # the user saved something there since
    dev.store[pos[20] // 4096 + 3] = new
    ok, msg = engine.restore_backup(pend[0])
    check("...but not over data that arrived since", dev.store[pos[20] // 4096 + 3] == new and not ok and
          len(engine.pending_backups()) == 1, msg)
    for m in engine.pending_backups():
        engine.discard_backup(m)

    # ---- the drive's memory repeats what was just written, but it stored nothing
    dev = SimVolume(L)
    last, rd, wr = {}, dev.read, dev.write

    def buffered_read(buf, p, n):
        rd(buf, p, n)
        if last.get("p") == p and last["n"] == n:
            buf.view[:n] = last["d"]
        last.clear()

    def buffered_write(buf, p, n):
        dev.total = getattr(dev, "total", 0) + 1
        if dev.total <= 1 + 256 + 100:
            return wr(buf, p, n)
        last.update(p=p, n=n, d=bytes(buf.view[:n]))
    dev.read, dev.write = buffered_read, buffered_write
    r, a, pend = run_quick(base, dev)
    check("drive stops storing while its data is put back, but repeats it from memory: saved data kept",
          dev.damaged_sectors() and len(pend) == 1, f"{len(dev.damaged_sectors())} {len(pend)}")
    for m in pend:
        engine.discard_backup(m)

    # ---- a drive that locks itself part-way
    def locks_after(n_):
        def before(d, o, p, n, k):
            if o == "write" and d.total > n_:
                raise WinIOError(19, "The media is write protected")
        return before
    r, a, pend = run_quick(base, acting(locks_after(101)))
    check("quick test: drive makes itself write-protected while writing: faulty, saved data kept", a["kind"] == "faulty" and
          len(pend) == 1 and any("made itself write-protected" in n for n in r.notes), f"{a['label']} {r.fatal_error}")
    check("...and the report doesn't claim every spot was checked", r.checked_samples == 100 and
          "stopped after checking 100 of 256 spots" in report.build_html(r.to_dict()), r.checked_samples)
    for m in pend:
        engine.discard_backup(m)
    r, a, pend = run_quick(base, acting(locks_after(1 + 256 + 10)))
    check("...while its data is put back: faulty, not passed", a["kind"] == "faulty" and len(pend) == 1, a["label"])
    for m in pend:
        engine.discard_backup(m)
    r, a, pend = run_quick(base, acting(once("write", pos[9], 1, 19)))
    check("quick test: 'write-protected' once, fine when tried again: passes, with a note", a["kind"] == "pass" and not pend and
          r.rereads == 1, a["label"])
    for op in ("write", "create"):
        r, a, _ = run_full(f, "healthy", hook=raising(op, 128 * MiB, 19, times=1))
        check(f"full test: the same ({op})", a["kind"] == "pass" and r.rereads == 1, a["label"])
    r, a, pend = run_quick(base, acting(locks_after(0)))
    check("...from the start: not tested", a["kind"] == "error" and not pend, a["label"])

    # ---- missing memory that changes a little on every read
    def shimmer(d, buf, p, n, k):
        if p >= 3 * GiB:
            for s_ in range(0, n, 4096):
                buf.view[s_:s_ + 4096] = b"\xff" * 4096
                buf.view[s_ + (k * 7 + s_ // 4096) % 4000] = k % 250
    dev = acting(after=shimmer, behaviour="discard", capacity=3 * GiB)
    r, a, pend = run_quick(base, dev)
    page = report.build_html(r.to_dict())
    check("missing memory that isn't steady: no errors invented", r.error_samples == 0 and not r.read_errors and
          "reported errors" not in page and a["label"] == "Not genuine (fake capacity)", f"{a['label']} {r.error_samples} {r.read_errors}")

    # ---- cancelling while the names are checked
    real_list, real_link, real_dir = os.listdir, engine._is_link, os.path.isdir
    calls = []

    def stop():
        if len(calls) > 10:
            raise engine.Cancelled()
    os.listdir = lambda p: (calls.append(p), ["a", "b"] if len(calls) < 2000 else [])[1]
    engine._is_link, os.path.isdir = (lambda p: False), (lambda p: True)
    try:
        engine.wipe_drive(make_sim_drive(f, GiB), None, stop)
    except engine.Cancelled:
        pass
    except OSError:
        pass
    finally:
        os.listdir, engine._is_link, os.path.isdir = real_list, real_link, real_dir
    check("cancelling works while names are being checked", len(calls) < 20, len(calls))

    # ---- verdicts
    engine._LockedVolume = saved_lock
    d = dict(letter="Z", total=32 * 10**9, disk_size=32 * 10**9, partition_length=32 * 10**9)
    ok_ = dict(engine.TestResult(mode="full", drive={}).to_dict(), drive=d, completed=True, cells=["good"] * 128)
    w = dict(ok_, planned_bytes=29 * 10**9, tested_bytes=29 * 10**9, existing_bytes=3 * 10**9, bad_bytes=21 * 10**9,
             first_bad_offset=0, aliased_sectors=5_000_000, alias_period=5 * 10**9, alias_distances=[[8 * 10**9, 9], [5 * 10**9, 3]])
    check("wrap-around fake with files between the places: still not genuine", report.analyse(w, None)["kind"] == "fake",
          report.analyse(w, None)["label"])
    aw = report.analyse(dict(ok_, planned_bytes=29 * 10**9, tested_bytes=29 * 10**9, existing_bytes=3 * 10**9,
                             bad_bytes=21 * 10**9, first_bad_offset=0, aliased_sectors=5_000_000, alias_period=5 * 10**9,
                             alias_distances=[[8 * 10**9, 9], [5 * 10**9, 3]]), None)
    check("wrap-around accepted because of existing files: failed area is what was measured, not more",
          aw["failed"] == 21 * 10**9 and aw["usable"] == 11 * 10**9, (aw["failed"], aw["usable"]))
    w = dict(ok_, planned_bytes=16 * 10**9, tested_bytes=16 * 10**9, existing_bytes=15 * 10**9, bad_bytes=4 * 10**6,
             first_bad_offset=10**9, aliased_sectors=1000, alias_period=10**9, alias_distances=[[10**9, 1000]])
    check("one misplaced piece on a half-full drive: still only a fault", report.analyse(w, None)["kind"] == "faulty",
          report.analyse(w, None)["label"])
    big = dict(d, total=128 * 10**9, disk_size=128 * 10**9, partition_length=128 * 10**9)
    full = dict(ok_, drive=big, existing_bytes=1245 * 10**8, planned_bytes=34 * 10**8, tested_bytes=34 * 10**8,
                first_bad_offset=28 * 10**8, bad_bytes=6 * 10**8)
    page = report.build_html(full)
    check("nearly full drive losing all from one point on: the report doesn't rule out a fake",
          report.analyse(full, None)["label"] == "Faulty, possibly fake" and "rather than a fake" not in page and
          "not in one block" not in page and "from one point in the free space" in page,
          report.analyse(full, None)["label"])
    r, a, pend = run_quick(base, acting(once("read", pos[9], 3)))
    check("a pass after a failed read doesn't claim there were no errors",
          "No errors were reported" not in report.build_html(r.to_dict()), a["label"])
    engine.BUSY_TRIES, engine.BUSY_WAIT, engine.RETRY_WAIT = saved_wait
    engine._LockedVolume = saved_lock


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


def label_checks():
    """A drive that works but is smaller than the label the user typed in."""
    d = dict(letter="Z", total=32 * 10**9, disk_size=32 * 10**9, partition_length=32 * 10**9)
    ok = dict(engine.TestResult(mode="full", drive={}).to_dict(), drive=d, completed=True, tested_bytes=31 * 10**9,
              planned_bytes=31 * 10**9, cells=["good"] * 128)
    a, page = report.analyse(ok, 128), report.build_html(ok, "Sim", 128)
    check("works, but smaller than its label: says so", a["label"] == "Passed, but smaller than its label" and
          "The label says 128 GB" in page and "can be used normally" not in page, a["label"])
    a, page = report.analyse(ok, 32), report.build_html(ok, "Sim", 32)
    check("right label: a plain pass", a["label"] == "Passed" and "The label says" not in page, a["label"])
    wrap = dict(ok, bad_bytes=20 * 10**9, first_bad_offset=0, aliased_sectors=5 * 10**6, alias_period=11 * 10**9,
                existing_bytes=5 * 10**9)
    check("wrap-around fake with files on it: says they were probably overwritten",
          "have probably been overwritten" in report.build_html(wrap, "Sim", None))


def report_suite():
    label_checks()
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
    dead_early = dict(unreadable, stopped_early=True, planned_bytes=30 * GiB, cells=["bad"] * 2 + ["untested"] * 126)
    page = report.build_html(dead_early)
    check("nothing readable, stopped early: plain 'faulty', says nothing about the drive's end",
          report.analyse(dead_early, None)["label"] == "Faulty" and "end of the drive" not in page
          and "test stopped early because" in page)
    big = dict(whole, total=2_096_639_016_960, disk_size=2_097_152_000_000, partition_length=2_097_135_222_784)
    full_fake = dict(base, drive=big, existing_bytes=100 * 10**9, bad_bytes=GiB, good_bytes=0, first_bad_offset=0,
                     garbage_sectors=GiB // 4096, cells=["bad"] + ["untested"] * 127, stopped_early=True)
    tiny = dict(base, drive=big, tested_bytes=6 * GiB, planned_bytes=2_000 * GiB, bad_bytes=2 * GiB,
                first_bad_offset=4 * GiB, garbage_sectors=2 * GiB // 4096, stopped_early=True,
                cells=["good", "bad"] + ["untested"] * 126)
    a, page = report.analyse(tiny, None), report.build_html(tiny)
    check("'2 TB' fake with 4 GB of memory: 'less than 1%', never 'about 0%'", a["kind"] == "fake" and
          "stores less than 1% of it" in page and "about 0%" not in page, a["label"])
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
        review_full_suite(work)
        for k, v in originals.items():
            setattr(winio, k, v)
        unsafe_name_suite(work)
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
