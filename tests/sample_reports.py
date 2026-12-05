"""Render reports from synthetic results (one is a replay of a real fake-card run)
so the report layout can be checked without a card. Usage:
    python -m tests.sample_reports <output folder>"""
import sys

from flashtester import report

DRIVE = {"letter": "E", "label": "", "filesystem": "exFAT", "total": 33549156352, "free": 33548861440,
         "disk_number": 2, "disk_size": 33554432000, "partition_offset": 16384, "vendor": "Generic",
         "product": "USB3.0 CRW   -SD", "serial": "2012062914345300", "bus": "USB", "entries": []}


def base(**kw):
    r = dict(mode="full", drive=dict(DRIVE), started="2026-12-04T13:00:00", finished="2026-12-04T14:15:00",
             completed=True, cancelled=False, fatal_error=None, tested_bytes=33478934528, good_bytes=0, bad_bytes=0,
             first_bad_offset=None, last_good_before_bad=None, aliased_sectors=0, garbage_sectors=0, write_errors=0,
             read_errors=0, write_speed=11.8e6, read_speed=19.7e6, read_speed_good=23.0e6, write_seconds=2840,
             read_seconds=1697, samples=0, sample_size=0, bad_samples=0, restore_problems=0, cells=[], notes=[])
    r.update(kw)
    return r


def full_fake():
    cells = ["good"] * 16 + ["partial"] + ["bad"] * 111
    return base(bad_bytes=29226778624, first_bad_offset=4252155904, garbage_sectors=7135444, cells=cells)


def full_pass():
    d = dict(DRIVE, disk_size=31914983424, total=31910789120)
    return base(drive=d, tested_bytes=31840000000, cells=["good"] * 128, read_speed=90e6, read_speed_good=90e6,
                write_speed=60e6, write_seconds=530, read_seconds=354)


def quick_fake():
    n = 256
    d = dict(DRIVE, partition_length=33554415616)
    pos = [2**20 + (33554415616 - 2**20 - 2**20) * i // (n - 1) // 4096 * 4096 for i in range(n)]
    first_bad = next(i for i, p in enumerate(pos) if p >= 4252155904)
    cells = ["good"] * first_bad + ["bad"] * (n - first_bad)
    return base(mode="quick", drive=d, finished="2026-12-04T13:02:10", tested_bytes=n * 2**20, samples=n, sample_size=2**20,
                bad_samples=n - first_bad, bad_bytes=(n - first_bad) * 2**20, first_bad_offset=pos[first_bad],
                last_good_before_bad=pos[first_bad - 1] + 2**20, garbage_sectors=(n - first_bad) * 256,
                cells=cells, write_seconds=24, read_seconds=13, write_speed=11e6, read_speed=20e6)


def full_faulty():
    cells = ["good"] * 128
    for i in (9, 40, 77):
        cells[i] = "partial"
    return base(bad_bytes=3 * 4096 * 17, first_bad_offset=2_400_000_000, garbage_sectors=51, cells=cells)


if __name__ == "__main__":
    out = sys.argv[1]
    for name, r, brand, cap in [("fake", full_fake(), "Kingston Canvas Select Plus", 32),
                                ("pass", full_pass(), "SanDisk Ultra", 32),
                                ("quickfake", quick_fake(), "Kingston Canvas Select Plus", 32),
                                ("faulty", full_faulty(), "", None)]:
        path, a = report.save_report(r, brand, cap, folder=out)
        print(name, a["kind"], path)
