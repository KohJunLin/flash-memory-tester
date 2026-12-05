"""Runs FullTest against a folder on the local disk, with a simulated fake card.
Usage: python -m tests.engine_smoke <empty work folder>
No real card needed: the drive is replaced by a folder and the 'card' loses
everything written past FAKE_AFTER bytes (like the real fake card did)."""
import dataclasses
import os
import sys
import threading

from flashtester import engine, report, winio

MiB = 2**20
TOTAL = 320 * MiB
FAKE_AFTER = 192 * MiB


def run(folder: str, fake: bool):
    os.makedirs(folder, exist_ok=True)
    drive = winio.DriveInfo(letter="Z", label="SIM", filesystem="exFAT", total=TOTAL + 64 * MiB,
                            free=TOTAL + 64 * MiB, disk_size=TOTAL + 64 * MiB, vendor="Simulated", product="Card")

    class SimDrive(winio.DriveInfo):
        @property
        def root(self):
            return folder

    sim = SimDrive(**dataclasses.asdict(drive))
    engine.winio.get_drive_info = lambda letter: sim
    engine.FILE_SIZE = 64 * MiB

    real_handle = engine.Handle

    class FakeHandle(real_handle):
        def __init__(self, path, write, create=False, share=0):
            super().__init__(path, write, create, share)
            self.base = int(os.path.basename(path)[:4]) * engine.FILE_SIZE if path.endswith(".dat") else 0
            self.pos = 0

        def read(self, buf, n):
            super().read(buf, n)
            if fake and self.base + self.pos >= FAKE_AFTER:
                buf.view[:n] = os.urandom(n)        # data past the real capacity comes back as junk
            self.pos += n

        def seek(self, offset):
            super().seek(offset)
            self.pos = offset

    engine.Handle = FakeHandle
    events = []
    t = engine.FullTest(sim, lambda k, **d: events.append(k), threading.Event())
    r = t.run()
    engine.Handle = real_handle
    left = os.listdir(folder)
    a = report.analyse(r.to_dict(), 32)
    print(f"fake={fake} completed={r.completed} err={r.fatal_error} tested={r.tested_bytes} bad={r.bad_bytes} "
          f"first_bad={r.first_bad_offset} verdict={a['kind']} usable={a.get('usable')} leftover={left} "
          f"events={ {k: events.count(k) for k in set(events)} }")
    cells = "".join({"good": "g", "bad": "b", "partial": "p", "untested": ".", "written": "w"}[c] for c in r.cells)
    print("  map:", cells)
    return r


if __name__ == "__main__":
    base = sys.argv[1]
    ok = run(os.path.join(base, "healthy"), fake=False)
    bad = run(os.path.join(base, "fake"), fake=True)
    assert ok.completed and ok.bad_bytes == 0, "healthy card should pass"
    assert bad.first_bad_offset == FAKE_AFTER and bad.bad_bytes == ok.tested_bytes - FAKE_AFTER, "fake detection wrong"
    print("OK")
