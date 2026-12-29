"""Render reports from synthetic results (one is a replay of a real fake-card run)
so the report layout can be checked without a card. Usage:
    python -m tests.sample_reports <output folder>"""
import sys

from flashtester import engine, report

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


def quick_maybe_fake(bad=2):
    """A real "2 TB" stick: 2,000,000 MiB, two of the first spots failed. bad=0: the same stick passing."""
    n = 256
    size = 2_097_152_000_000
    d = dict(DRIVE, disk_size=size, total=2_096_639_016_960, partition_length=2_097_135_222_784, filesystem="FAT32",
             vendor="", product="Flash Disk 3.0")
    return base(mode="quick", drive=d, finished="2026-12-04T13:03:00", tested_bytes=n * 2**20, samples=n,
                checked_samples=n, sample_size=2**20, bad_samples=bad, bad_bytes=2031616 if bad else 0,
                first_bad_offset=2**20 if bad else None, last_good_before_bad=0 if bad else None,
                garbage_sectors=496 if bad else 0, cells=["bad"] * bad + ["good"] * (n - bad),
                write_seconds=40, read_seconds=13, write_speed=6.6e6, read_speed=21e6, read_speed_good=21.4e6)


def full_newest_only():
    """A fake that keeps only the newest 4 GB written, without wrap-around stamps."""
    tested = 33478934528
    lost = tested - 4 * 2**30
    cells = ["bad" if (i + 1) * tested / 128 <= lost else "good" for i in range(128)]
    return base(bad_bytes=lost, first_bad_offset=0, garbage_sectors=lost // 4096, cells=cells)


def early(kind):
    """The "2 TB" stick with 32 GB of real memory, caught part-way. kind: discard | newest"""
    size, held, tested = 2_097_152_000_000, 32 * 10**9, 45 * 2**30
    d = dict(DRIVE, disk_size=size, total=2_096_639_016_960, partition_length=2_097_135_222_784, filesystem="FAT32",
             vendor="", product="Flash Disk 3.0")
    cells = (["good", "good", "bad"] if kind == "discard" else ["bad", "good", "good"]) + ["untested"] * 125
    return base(drive=d, finished="2026-12-04T15:40:00", tested_bytes=tested, planned_bytes=2_096_571_000_000,
                bad_bytes=tested - held, first_bad_offset=held if kind == "discard" else 0,
                garbage_sectors=(tested - held) // 4096, cells=cells, write_seconds=7300, read_seconds=2260,
                write_speed=6.6e6, read_speed=21e6, read_speed_good=21.4e6, checks=20, check_written=tested,
                check_spots=90, check_lost=30, stopped_early=True, displaced=kind == "newest")


def early_leaky():
    """The real "2 TB" stick seen with 1.2.2 (its numbers): 5.37 GB written, the first 3.42 GB intact, then 88% of
    the next 1.95 GB lost without errors, stopped early. 112 pieces came back from the wrong place."""
    r = early("discard")
    return dict(r, tested_bytes=5_368_709_120, bad_bytes=1_715_765_248, first_bad_offset=3_421_601_792,
                first_bad_place=3_421_765_632, garbage_sectors=418_776, aliased_sectors=112, existing_bytes=163_840,
                check_spots=80, check_lost=26, check_written=5_368_709_120, checks=5,
                cells=["partial"] + ["untested"] * 127)


def early_long_tail():
    """The same stick with the new rule: written 4 GiB past the first loss (about 7.7 GB), then 95% of the tail is lost."""
    tested = 7_710_000_000
    tail = tested - 3_421_601_792
    return dict(early_leaky(), tested_bytes=tested, bad_bytes=int(tail * 0.95) // 4096 * 4096,
                garbage_sectors=int(tail * 0.95) // 4096 - 112, check_written=5_368_709_120)


def early_away():
    """The same stick with a damaged file system: Windows put every new file 10 GiB in, none of it was kept. Stopped early."""
    r = early("discard")
    tested = 1_610_612_736
    return dict(r, tested_bytes=tested, bad_bytes=tested, first_bad_offset=0, first_bad_place=10_737_451_008,
                at_start=False, garbage_sectors=tested // 4096, existing_bytes=163_840, checks=2, check_spots=128,
                check_lost=128, check_written=tested, cells=["bad"] + ["untested"] * 127,
                notes=["Windows did not start writing at the beginning of the free space, so the part of the drive "
                       "before the first test file was not tested. If it matters, unplug the drive, plug it in again and "
                       "close other programs using it before the next test."])


def early_away_fake():
    """The real "2 TB" stick with the 1.2.3 exe: its test data started 2.1 GB in; the loss was found at 3.42 GB."""
    r = early_long_tail()
    tested = 6_442_450_944
    return dict(r, tested_bytes=tested, bad_bytes=5_171_412_992, first_bad_offset=1_270_251_520,
                first_bad_place=3_417_767_936, at_start=False, aliased_sectors=224, existing_bytes=1_610_809_344,
                cells=["partial"] + ["untested"] * 127,
                notes=["Windows did not start writing at the beginning of the free space, so the part of the drive "
                       "before the first test file was not tested. If it matters, unplug the drive, plug it in again and "
                       "close other programs using it before the next test."])


def full_wrap():
    """A 32 GB fake with 4 GiB of real memory that wraps around: only the last 4 GiB written survive."""
    period = 4 * 2**30
    tested = 33478934528
    good_from = tested - period
    cells = ["bad" if (i + 1) * tested / 128 <= good_from else "good" for i in range(128)]
    return base(bad_bytes=good_from, first_bad_offset=0, aliased_sectors=good_from // 4096,
                alias_distances=[[period * 7, 900000], [period, 120000]], alias_period=period, cells=cells)


def partial_pass():
    d = dict(DRIVE, total=268_435_456, partition_length=268_435_456, disk_size=31_914_983_424, filesystem="FAT32")
    return base(drive=d, tested_bytes=200_000_000, cells=["good"] * 128, write_seconds=20, read_seconds=10)


def disconnected():
    cells = ["good"] * 50 + ["written"] * 78
    return base(completed=False, disconnected=True, tested_bytes=13_000_000_000, planned_bytes=33478934528, cells=cells,
                fatal_error="The card was disconnected during the test, or the card reader stopped responding.")


def read_only():
    """The real 8 GB Strontium card: failed, read-only, 4.3 GB already used by files."""
    d = dict(DRIVE, total=7901020160, free=3588784128, disk_size=7909408768, filesystem="FAT32")
    cells = ["bad"] + ["untested"] * 127
    return base(drive=d, finished="2026-12-04T13:00:20", tested_bytes=8 * 2**20, planned_bytes=3519021056,
                existing_bytes=7901020160 - 3588784128, bad_bytes=8 * 2**20, first_bad_offset=0,
                garbage_sectors=2048, writes_ignored=True, unchanged_sectors=2048, cells=cells,
                write_speed=0, read_speed=0, read_speed_good=0, write_seconds=0, read_seconds=0)


def fake_with_files():
    """A 32 GB fake with 4 GiB real, 1.5 GB already used by files."""
    existing = 1_500_000_000
    tested = 31_900_000_000
    fb = 4 * 2**30 - existing
    cells = ["good" if (i + 1) * tested / 128 <= fb else "bad" for i in range(128)]
    return base(drive=dict(DRIVE, free=tested + 64 * 2**20), tested_bytes=tested, planned_bytes=tested,
                existing_bytes=existing, bad_bytes=tested - fb, first_bad_offset=fb,
                garbage_sectors=(tested - fb) // 4096, cells=cells)


def fake_with_files_beyond():
    """The real 32 GB fake card (4.25 GB real) in 1.2.0: 1 GB of used space lay beyond the real memory."""
    tested, planned, fb = 6_442_450_944, 32_480_000_000, 4_252_155_904
    cells = ["good"] * 16 + ["partial"] + ["bad"] * 9 + ["untested"] * 102
    return base(drive=dict(DRIVE, free=planned + 64 * 2**20), tested_bytes=tested, planned_bytes=planned,
                existing_bytes=1_000_439_808, bad_bytes=tested - fb, first_bad_offset=fb, first_bad_place=fb,
                garbage_sectors=(tested - fb) // 4096, cells=cells, stopped_early=True, checks=6)


def quick_pass():
    d = dict(DRIVE, disk_size=31914983424, total=31910789120, partition_length=31910789120)
    return base(mode="quick", drive=d, finished="2026-12-04T13:00:40", tested_bytes=256 * 2**20, samples=256,
                checked_samples=256, sample_size=2**20, cells=["good"] * 256, write_seconds=8, read_seconds=4,
                write_speed=33e6, read_speed=80e6, read_speed_good=80e6)


def errors_from_half():
    """A drive that gives read errors on its whole second half."""
    d = dict(DRIVE, disk_size=31914983424, total=31910789120)
    tested, fb = 31_843_155_968, 15_921_577_984
    return base(drive=d, tested_bytes=tested, bad_bytes=tested - fb, first_bad_offset=fb, cells=["good"] * 64 + ["bad"] * 64,
                garbage_sectors=(tested - fb) // 4096, read_errors=(tested - fb) // (4 * 2**20))


def fake_long_notes():
    """As above with the most notes a report shows: page 1 must still fit."""
    note = ("This is a long note of the kind the full test adds when something unusual happened, such as Windows not "
            "starting at the beginning of the drive, which keeps the test from stopping early.")
    return dict(fake_with_files_beyond(), notes=[f"{i}. {note}" for i in range(1, 7)], write_errors=3)


def fake_mostly_full():
    """A 32 GB fake with 31 GB real, 24 GB of it used by files: the files block is at its widest."""
    existing, tested = 24_000_000_000, 9_000_000_000
    fb = 7_000_000_000
    cells = ["good" if (i + 1) * tested / 128 <= fb else "bad" for i in range(128)]
    return base(drive=dict(DRIVE, free=tested + 64 * 2**20), tested_bytes=tested, planned_bytes=tested,
                existing_bytes=existing, bad_bytes=tested - fb, first_bad_offset=fb, first_bad_place=existing + fb,
                garbage_sectors=(tested - fb) // 4096, cells=cells)


def write_stop():
    """The drive stopped accepting data part-way; everything before that reads back correctly."""
    d = dict(DRIVE, disk_size=31914983424, total=31910789120)
    return base(drive=d, tested_bytes=12_000_000_000, planned_bytes=31_840_000_000, write_errors=1,
                cells=["good"] * 48 + ["untested"] * 80,
                notes=["Write error at 12.00 GB: The request could not be performed because of an I/O device error"])


def quick_locked():
    """The drive made itself write-protected during a quick test."""
    return dict(quick_pass(), write_errors=1, backup_kept=True, tested_bytes=100 * 2**20, checked_samples=100,
                planned_bytes=256 * 2**20, cells=["good"] * 100 + ["untested"] * 156,
                notes=["Some of the drive's original data could not be put back. It is saved on this PC, and the app offers to put "
                       "it back (also the next time it starts). Don't use the drive until then.",
                       "The drive made itself write-protected during the test. Drives do that when they fail. (On a full-size SD "
                       "card, also check the small lock switch.)", "100 spot(s) could not be written back."])


def unsteady():
    """A few spots that read differently each time."""
    cells = ["good"] * 256
    cells[40] = cells[41] = cells[90] = "bad"
    return dict(quick_pass(), bad_samples=3, unsteady_samples=3, bad_bytes=3 * 2**20, garbage_sectors=768, cells=cells)


def nearly_full():
    """Nearly full drive: everything in the last part of the little free space is lost."""
    tested, fb = 1_000_000_000, 800_000_000
    d = dict(DRIVE, disk_size=31914983424, total=31910789120, partition_length=31910789120)
    return base(drive=d, tested_bytes=tested, planned_bytes=tested, existing_bytes=30_800_000_000, bad_bytes=tested - fb,
                first_bad_offset=fb, garbage_sectors=(tested - fb) // 4096, cells=["good"] * 102 + ["bad"] * 26)


def stopped(error, tested=12_000_000_000):
    """Something other than the drive ended the full test."""
    d = dict(DRIVE, disk_size=31914983424, total=31910789120)
    return base(drive=d, completed=False, tested_bytes=tested, planned_bytes=31_840_000_000, fatal_error=str(error),
                error_kind=error.error_kind, cells=["good"] * 48 + ["untested"] * 80 if tested else [])


def wrap_with_files():
    """A wrap-around fake that held files: they have probably been overwritten."""
    r = full_wrap()
    return dict(r, existing_bytes=1_500_000_000, drive=dict(r["drive"], total=r["tested_bytes"] + 1_500_000_000 + 64 * 2**20))


if __name__ == "__main__":
    out = sys.argv[1]
    for name, r, brand, cap in [("fake", full_fake(), "Kingston Canvas Select Plus", 32),
                                ("pass", full_pass(), "SanDisk Ultra", 32),
                                ("quickfake", quick_fake(), "Kingston Canvas Select Plus", 32),
                                ("faulty", full_faulty(), "", None),
                                ("quickmaybe", quick_maybe_fake(), "", None),
                                ("quickpassmaybe", quick_maybe_fake(0), "", None),
                                ("newestonly", full_newest_only(), "NoName Ultra", 32),
                                ("early", early("discard"), "NoName 2TB", 2000),
                                ("earlynewest", early("newest"), "NoName 2TB newest", 2000),
                                ("earlyleaky", early_leaky(), "NoName 2TB leaky", 2000),
                                ("earlylongtail", early_long_tail(), "NoName 2TB long tail", 2000),
                                ("earlyaway", early_away(), "NoName 2TB away", 2000),
                                ("earlyawayfake", early_away_fake(), "NoName 2TB away fake", 2000),
                                ("wrap", full_wrap(), "NoName Ultra", 32),
                                ("partial", partial_pass(), "Raspberry Pi card", 32),
                                ("disconnected", disconnected(), "SanDisk Ultra", 32),
                                ("readonly", read_only(), "Strontium", 8),
                                ("fakefiles", fake_with_files(), "NoName Extreme", 32),
                                ("filesbeyond", fake_with_files_beyond(), "Files beyond", 32),
                                ("quickpass", quick_pass(), "Quick pass", 32),
                                ("errors", errors_from_half(), "Errors half", 32),
                                ("longnotes", fake_long_notes(), "Long notes", 32),
                                ("mostlyfull", fake_mostly_full(), "Mostly full", 32),
                                ("smaller", full_pass(), "Smaller than label", 64),
                                ("smallerpartial", partial_pass(), "Smaller partial", 64),
                                ("writestop", write_stop(), "Write stop", 32),
                                ("blocked", stopped(engine.FullTestBlocked()), "Blocked", 32),
                                ("blockedatonce", stopped(engine.FullTestBlocked(), 0), "Blocked at once", 32),
                                ("inuse", stopped(engine.TestFilesInUse()), "In use", 32),
                                ("spacetaken", stopped(engine.SpaceTaken(12 * 10**9, 31_840_000_000)), "Space taken", 32),
                                ("wrapfiles", wrap_with_files(), "Wrap files", 32),
                                ("quicklocked", quick_locked(), "Quick locked", 32),
                                ("unsteady", unsteady(), "Unsteady", 32),
                                ("nearlyfull", nearly_full(), "Nearly full", 32)]:
        path, a = report.save_report(r, brand, cap, folder=out)
        print(name, a["kind"], path)
