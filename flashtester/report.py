"""Turns a TestResult into a two-page A4 report (HTML, printed to PDF by Edge)."""
from __future__ import annotations

import html
import json
import glob
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import time
from datetime import datetime

from . import APP_NAME, __version__, winio

GB = 1e9


def gb(n, digits=2):
    return winio.fmt_gb(n, digits)


def size(n) -> str:
    """Human-friendly decimal size that never collapses small amounts to 0.00 GB."""
    if n is None:
        return "?"
    if n >= 1e9 or n == 0:
        return gb(n)
    if n >= 1e6:
        return f"{n / 1e6:.1f} MB"
    return f"{n / 1e3:.1f} KB"


def pct(part, whole) -> str:
    if not whole:
        return ""
    v = part / whole * 100
    if 0 < v < 0.1:
        return "<0.1%"
    if 99.9 < v < 100:
        return ">99.9%"
    return f"{v:.1f}%"


def rough_share(part, whole) -> str:
    """A rough percentage for prose. Never "about 0%": a "2 TB" fake with 4 GB of memory stores 0.2%."""
    v = part / whole * 100 if whole else 0
    return "less than 1%" if v < 1 else f"only about {v:.0f}%"


def mbps(n):
    return f"{n / 1e6:.1f} MB/s" if n else "n/a"


def esc(s) -> str:
    return html.escape(str(s or ""))


def minutes(sec: float) -> str:
    m = round(sec / 60)
    if m < 1:
        return "under a minute"
    return f"about {m} minute{'s' if m != 1 else ''}"


def duration(r: dict) -> str:
    try:
        sec = (datetime.fromisoformat(r["finished"]) - datetime.fromisoformat(r["started"])).total_seconds()
    except (KeyError, TypeError, ValueError):
        sec = r.get("write_seconds", 0) + r.get("read_seconds", 0)
    return minutes(sec).capitalize()


HOME_URL = "github.com/KohJunLin/flash-memory-tester"

# ----------------------------------------------------------------- verdict
def _normalise(r: dict) -> dict:
    """A run that didn't finish, wasn't stopped and didn't lose the card ended in an error, even if the
    error had no message: it must never read as a clean pass."""
    if not r.get("fatal_error") and not r.get("completed", True) and not r.get("cancelled") \
            and not r.get("disconnected"):
        r = dict(r, fatal_error="The test stopped because of an unexpected error.")
    return r


def suspicious_size(n: int) -> bool:
    """A round binary size that is also at or just above a size drives are sold as (32,000 MiB as "32 GB",
    2,000,000 MiB as "2 TB"). Typical of reprogrammed fakes. Genuine drives can report round sizes too, but
    nearly always below the label, and those don't count."""
    if not n or (n % (1000 * 2**20) and n % 2**30):
        return False
    labels = [2**k * GB for k in range(11)] + [1000 * 2**k * GB for k in range(5)]
    return any(x <= n <= x * 1.1 for x in labels)


def analyse(r: dict, claimed_gb: float | None) -> dict:
    """Work out the verdict and the headline numbers from a result dict."""
    r = _normalise(r)
    d = r["drive"]
    reported = d.get("disk_size") or d.get("total") or 0
    part_len = d.get("partition_length")
    a = {"reported": reported, "claimed": claimed_gb * GB if claimed_gb else None,
         "round_size": bool(reported) and (reported % (1000 * 2**20) == 0 or reported % 2**30 == 0),
         }
    tested, bad, fb = r["tested_bytes"], r["bad_bytes"], r["first_bad_offset"]
    quick = r["mode"] == "quick"
    # The drive letter covers only part of the device: the rest went untested. The full test writes files, so it
    # can't reach further than the file system, which can be smaller than its partition.
    reach = min(part_len, d.get("total") or part_len) if part_len and not quick else part_len
    a["partial"] = bool(d.get("disk_size") and reach and reach < 0.9 * d["disk_size"])
    a["part_len"] = reach if a["partial"] else part_len
    period = r.get("alias_period")
    space = part_len or d.get("total") or reported
    a["wrap"] = bool(period) and r.get("aliased_sectors", 0) > 0 and period < space * 0.97
    if not quick and a["wrap"]:
        # A handful of misplaced blocks among much lost data is no wrap-around, and gives no real size (V1, V8).
        # Files that couldn't be read are not silent loss (common with wrap-around fakes), so they don't count here;
        # and a tiny loss is never enough.
        silent = max(bad - r.get("read_errors", 0) * 4 * 2**20, 0)
        if r["aliased_sectors"] * 4096 < 0.5 * silent or r["aliased_sectors"] * 4096 < 0.01 * tested:
            a["wrap"] = False
    if not quick and a["wrap"] and tested - bad > 1.02 * period:
        # More survived than such a fake could hold: a few misplaced blocks, not wrap-around. (The quick test checks
        # this on the drive itself.) But distances are counted in test data, and existing files lying in between make
        # them shorter. Then much must be lost, and most of what was lost replaced by data from elsewhere.
        a["wrap"] = tested - bad <= 1.02 * (period + r.get("existing_bytes", 0)) and bad >= 0.25 * tested and             r["aliased_sectors"] * 4096 >= 0.5 * bad
        period = tested - bad + r.get("existing_bytes", 0)     # like a measured period: the existing files count in it
    # Full test: files already on the card come before the free space that was tested.
    existing = 0 if quick else r.get("existing_bytes", 0)
    a["existing"] = existing
    a["has_existing"] = existing > 0.01 * (d.get("total") or reported or 1)
    # Nothing written was kept anywhere, not even at the start: a failed (usually read-only) card,
    # not a fake (fakes store their first gigabytes correctly).
    # Only areas that could actually be read back count: a card that can't be read at all is faulty,
    # not "not saving".
    if quick:
        skipped = r.get("read_errors", 0) + r.get("unsteady_samples", 0)        # nothing was written there, or it can't be read
        compared = r.get("checked_samples", 0) - skipped
        nothing_kept = compared >= 2 and r["bad_samples"] - skipped >= compared
    else:
        unread = r.get("read_errors", 0) * 4 * 2**20          # full test: read errors are counted per 4 MiB chunk
        compared = tested - unread
        # (if the test data didn't go to the start, a fake's working part may not have been tested)
        nothing_kept = compared > 0 and bad - unread >= 0.99 * compared and (fb or 0) == 0 and r.get("at_start", True)
    # Full test that stopped filling the drive because much of the data written so far was gone.
    early = a["early"] = bool(r.get("stopped_early"))
    # Data that had been stored correctly vanished as more was written, oldest first.
    a["displaced"] = not quick and bool(r.get("displaced")) and bad > 0 and unread <= 0.5 * bad and not a["wrap"]
    # Full test that ended before all the free space was filled, without having found much missing.
    a["short"] = not quick and not early and not r.get("writes_ignored") and tested < (r.get("planned_bytes") or 0)
    a["not_saving"] = (nothing_kept or r.get("writes_ignored", False)) and not a["wrap"] and not a["displaced"]
    # Quick test where the drive itself refused every write with an error: it says so, unlike a drive that
    # accepts writes and keeps nothing, so the report must not describe silent loss (V4, V8).
    a["refused"] = bool(a["not_saving"] and quick and not r.get("writes_ignored") and r.get("writes_refused"))
    # If existing files fill a fake card's real memory, its free space fails the same way.
    a["could_be_full_fake"] = a["not_saving"] and existing > min(0.25 * (d.get("total") or 1), GB)

    # (set below) Full test whose data Windows didn't put at the start of the free space, and nothing was kept from the first byte
    # on: all that is known is that the drive keeps nothing from there on (an upper limit for a fake's real memory),
    # not whether it kept anything before that. That can't be called "not genuine" (V1).
    a["tail_share"] = None
    a["upper"], a["upper_at"] = False, None
    a["not_at_start"] = not quick and r.get("at_start", True) is False
    a["claimed_mismatch"] = a["write_stop"] = False
    if r.get("fatal_error") and not tested and not r.get("disconnected"):
        a.update(kind="error", label="Test could not run")
        return a

    # The pattern of a fake (everything fails from one point on), but with errors reported by the drive instead of
    # data silently lost. Failing drives do that and fakes usually don't, so it isn't enough to say "not genuine".
    a["errors_from"] = None
    a["few_tested"] = False
    fake = False
    if quick:
        cells = r["cells"]
        idx = next((i for i, c in enumerate(cells) if c in ("bad", "partial")), None)
        if idx is not None:
            after = [c for c in cells[idx:] if c not in ("untested", "written")]
            # Fakes lose a large share of the card. Only the last few spots failing is wear or a fault.
            fake = r["bad_samples"] >= 2 and sum(c != "good" for c in after) >= 0.9 * len(after) and idx > 0 \
                and idx < 0.97 * len(cells)
            # (results saved before 1.2.2 don't have error_samples)
            errors = max(r.get("error_samples", 0), r.get("read_errors", 0), r["write_errors"])
            if fake and not a["wrap"] and errors > 0.5 * r["bad_samples"]:
                fake, a["errors_from"] = False, fb
            a["first_bad_index"] = idx
            a["end_only"] = idx >= 0.97 * len(cells)
    if a["wrap"]:
        # Wrap-around measures the real capacity directly, wherever the first error appeared.
        fake = True
        a["usable"] = period
        a["usable_text"] = f"≈ {gb(period, 1)}" if quick else gb(period)
        a["usable_range"] = (period, period)
        # Full test: test positions start after existing files, so the real memory covers
        # only (period - existing) of the tested area.
        a["failed"] = max(space - period, 0) if quick or early else max(tested - max(period - existing, 0), 0)
    elif quick:
        if fake:
            lo, hi = r["last_good_before_bad"] or 0, fb
            a["usable"] = (lo + hi) / 2
            a["usable_text"] = f"≈ {gb(a['usable'], 1)}"
            a["usable_range"] = (lo, hi)
            a["failed"] = max(r["drive"].get("partition_length", reported) - a["usable"], 0)
        else:
            a["usable"] = None
    else:
        if fb is not None and tested:
            tail = tested - fb
            # A fake stores its first part correctly, so failures must start after a working area.
            # Nor is it a fake if only a few percent of the drive is lost, however little free space was tested.
            # (After an early stop the drive's end wasn't tested: what lies beyond is what the plan still had to write.)
            # (Only where silent loss is the main loss: with read errors the old reading stays, and so does its wording.)
            if not early:
                small = tail < 0.03 * space
            else:
                small = bool(r.get("planned_bytes")) and unread <= 0.5 * bad and \
                    max(r["planned_bytes"] - fb, tail) < 0.03 * space
            fake = bad >= 0.9 * tail and bad >= 0.01 * tested and 0 < fb < 0.97 * tested and not small
            tail_lost = small and bad >= 0.9 * tail and fb > 0
            # With so little free space, a fake couldn't have lost more either.
            a["few_tested"] = tail_lost and fb < 0.97 * tested and tested < 0.25 * space and unread <= 0.5 * bad
            a["end_only"] = not early and (fb >= 0.97 * tested or tail_lost) and not a["few_tested"]
            if fb > 0 and tail > 0:
                a["tail_share"] = max(bad - unread, 0) / tail         # how much of what followed the first loss was lost
        if a["not_at_start"] and (fb or 0) == 0 and tested and bad - unread >= 0.99 * tested and not a["displaced"]:
            a["upper"], a["upper_at"] = True, r.get("first_bad_place")
        # Test positions start at the free space, so add the space existing files occupy (approximate:
        # file systems don't always put free space after the files).
        # Where Windows can tell where the first lost data was, that is the end of the real memory.
        place = r.get("first_bad_place")
        end = place if fb is not None and place is not None and fb <= place <= space else existing + (fb or 0)
        if fake and a["not_at_start"] and not a["displaced"] and not a["wrap"] and \
                (place is None or fb < max(64 * 2**20, 0.01 * tested)):
            fake = False       # nothing known below the loss, or where the data lay is unknown: no size can be stated (V1, V8)
        if fake and unread > 0.5 * bad:
            fake, a["errors_from"] = False, end
        a["usable"] = end if fake else max(tested - bad, 0)
        # Real memory not holding test data holds existing files. Files that don't fit there lie beyond it.
        beyond = existing - max(end - (fb or 0), 0)
        a["files_beyond"] = beyond if fake and beyond > max(0.05 * existing, 64 * 2**20) else 0
        a["usable_text"] = (f"≈ {gb(a['usable'], 1)}" if a["has_existing"] else gb(a["usable"]))
        a["failed"] = bad
        if a["displaced"]:
            fake = True
            a["usable"] = max(tested - bad, 0)      # existing files are the first to go, so they don't count
            a["usable_text"] = f"≈ {gb(a['usable'])}"
        if early and fake:
            a["failed"] = max(space - a["usable"], 0)

    if r.get("cancelled") or r.get("disconnected") or (r.get("fatal_error") and tested):
        a.update(kind="incomplete", label="Test incomplete", fake_so_far=fake, bad_so_far=bad > 0,
                 nothing_checked=tested == 0)
    elif a["not_saving"]:
        a.update(kind="not_saving", label="Faulty (not saving data)", usable=0, usable_text=gb(0), failed=tested)
    elif fake:
        a.update(kind="fake", label="Not genuine (fake capacity)")
    elif bad or r["write_errors"] or r["read_errors"] or early:
        a.update(kind="faulty", label="Faulty")
    elif a["short"]:
        a.update(kind="incomplete", label="Test incomplete", fake_so_far=False, bad_so_far=False, nothing_checked=tested == 0)
    elif a["partial"]:
        a.update(kind="partial_pass", label="Passed for the part tested")
    else:
        a.update(kind="pass", label="Passed")

    # Some fakes hand out their small real memory as it is written to, or keep only the newest data. The quick
    # test writes too little to fill that memory, so most or all of its spots pass. On a full test, such a drive
    # loses a large share that needn't be at the end. Neither proves a fake, so the verdict only warns.
    a["odd_size"] = quick and suspicious_size(reported)
    if quick:
        # Only silent loss counts here: spots where the drive reported an error are not "silently lost" (V4).
        # (results saved before 1.2.2 don't have error_samples)
        # (write_errors also counts events that aren't spots, so error_samples is used when it exists)
        errs = r["error_samples"] if "error_samples" in r else max(r.get("read_errors", 0), r["write_errors"])
        quiet = r.get("checked_samples", 0) - errs - r.get("unsteady_samples", 0)
        a["big_loss"] = quiet > 0 and r["bad_samples"] - errs - r.get("unsteady_samples", 0) >= 0.25 * quiet
    else:
        a["big_loss"] = compared > 0 and bad - unread >= 0.25 * compared
    a["upper"] = a["upper"] and a["kind"] == "faulty"       # a fake found by old data vanishing, or an unfinished test, has its own text
    a["maybe_fake"] = (a["kind"] == "faulty" and (a["odd_size"] or a["big_loss"] or a["few_tested"] or
                                                a["errors_from"] is not None)) or \
                      (a["kind"] == "pass" and a["odd_size"])
    if a["maybe_fake"]:
        a["label"] = "Faulty, possibly fake" if a["kind"] == "faulty" else "Passed, but possibly fake"
    # All that was written reads back, but the drive then refused to take more.
    a["write_stop"] = a["kind"] == "faulty" and r["write_errors"] > 0 and not bad and not r.get("read_errors")
    a["claimed_mismatch"] = bool(a["claimed"]) and 0 < reported < a["claimed"] * 0.85
    if a["claimed_mismatch"] and a["kind"] == "pass" and not a["maybe_fake"]:
        a["label"] = "Passed, but smaller than its label"
    return a


# ----------------------------------------------------------------- map
def map_cells(r: dict, n_out: int = 64) -> list[str]:
    cells = r["cells"] or []
    if not cells:
        return []
    out = []
    for i in range(n_out):
        grp = cells[i * len(cells) // n_out:max((i + 1) * len(cells) // n_out, i * len(cells) // n_out + 1)]
        s = set(grp)
        if s == {"good"}:
            out.append("g")
        elif s == {"bad"}:
            out.append("b")
        elif s <= {"untested", "written"}:
            out.append("u")
        elif "good" in s and s <= {"good", "untested", "written"}:
            out.append("g")
        elif s <= {"bad", "untested", "written"}:
            out.append("b")
        else:
            out.append("p")
    return out


# ----------------------------------------------------------------- html
CSS = """
@page { size: A4 portrait; margin: 0; }
:root { --ink:#1f2937; --muted:#5b6472; --line:#d9dee5; --navy:#1e3a5f; --good:#2f855a; --good-bg:#e8f4ee;
        --bad:#c0392b; --bad-bg:#fbeceb; --warn:#b7791f; --warn-bg:#fdf6e7; --panel:#f5f7fa; --un:#cfd5dd; }
* { box-sizing: border-box; }
html, body { margin:0; padding:0; background:#fff; }
body { font-family:"Segoe UI", Arial, sans-serif; color:var(--ink); font-size:9.6pt; line-height:1.45;
       -webkit-print-color-adjust:exact; print-color-adjust:exact; }
.page { width:210mm; height:297mm; padding:16mm 18mm 14mm; position:relative; overflow:hidden; break-after:page; }
.page:last-child { break-after:auto; }
header.top { border-bottom:2px solid var(--navy); padding-bottom:4mm; margin-bottom:5mm; }
.eyebrow { font-size:8pt; letter-spacing:.12em; text-transform:uppercase; color:var(--muted); margin:0 0 1mm; }
h1 { font-size:20pt; color:var(--navy); margin:0; font-weight:600; }
.meta { margin-top:2mm; color:var(--muted); font-size:8.8pt; } .meta b { color:var(--ink); font-weight:600; }
h2 { font-size:11.5pt; color:var(--navy); margin:5.5mm 0 1.8mm; font-weight:600; }
p { margin:0 0 2mm; } ul { margin:0 0 2mm; padding-left:5mm; } li { margin-bottom:1.2mm; }
.verdict { padding:4mm 5mm; border-radius:1.5mm; border-left:4px solid; }
.verdict .label { font-size:8pt; text-transform:uppercase; letter-spacing:.1em; font-weight:700; }
.verdict .head { font-size:14pt; font-weight:600; margin:.5mm 0 1.5mm; }
.verdict p { margin:0; }
.v-bad { background:var(--bad-bg); border-color:var(--bad); } .v-bad .label { color:var(--bad); } .v-bad .head { color:#7f1d1d; }
.v-good { background:var(--good-bg); border-color:var(--good); } .v-good .label { color:var(--good); } .v-good .head { color:#1c4532; }
.v-warn { background:var(--warn-bg); border-color:var(--warn); } .v-warn .label { color:var(--warn); } .v-warn .head { color:#744210; }
.stats { display:grid; grid-template-columns:repeat(4,1fr); gap:3mm; margin-top:4.5mm; }
.stat { border:1px solid var(--line); border-radius:1.5mm; padding:3mm 3.5mm; }
.stat .v { font-size:15pt; font-weight:600; line-height:1.1; } .stat .k { font-size:8pt; color:var(--muted); margin-top:1mm; }
.stat.good .v { color:var(--good); } .stat.bad .v { color:var(--bad); }
.cells { display:grid; grid-template-columns:repeat(64,1fr); gap:.45mm; margin-top:2mm; }
.cell { height:9mm; border-radius:.4mm; }
.c-g { background:var(--good); } .c-b { background:var(--bad); } .c-p { background:var(--warn); } .c-u { background:var(--un); }
.dense { font-size:8.9pt; } .dense h2 { margin-top:4mm; } .dense li { margin-bottom:.7mm; }
.dense2 { font-size:7.8pt; line-height:1.38; } .dense2 h2 { margin:3mm 0 1mm; } .dense2 li { margin-bottom:.4mm; }
.dense2 .stats { margin-top:3mm; } .dense2 .stat { padding:2mm 3mm; } .dense2 .verdict { padding:3mm 4mm; }
.mapwrap { display:flex; gap:3mm; } .mapwrap .free { flex:1 1 0; min-width:0; }
.files { height:9mm; margin-top:2mm; border-radius:.4mm; }
.c-x { border:1px solid #8a94a3; background:repeating-linear-gradient(45deg, #fff 0 .7mm, #aab2be .7mm 1.4mm); }
.axis { position:relative; height:4mm; font-size:7.6pt; color:var(--muted); margin-top:1mm; }
.axis span { position:absolute; top:0; white-space:nowrap; }
.legend { display:flex; flex-wrap:wrap; gap:1mm 5mm; font-size:8.2pt; color:var(--muted); margin-top:1.5mm; }
.sw { display:inline-block; width:3mm; height:3mm; border-radius:.5mm; vertical-align:-.4mm; margin-right:1.5mm; }
.steps { counter-reset:s; list-style:none; padding:0; }
.steps li { counter-increment:s; position:relative; padding-left:8mm; margin-bottom:2mm; }
.steps li::before { content:counter(s); position:absolute; left:0; top:.2mm; width:5mm; height:5mm; border-radius:50%;
  background:var(--navy); color:#fff; font-size:7.8pt; font-weight:600; text-align:center; line-height:5mm; }
.callout { background:var(--panel); border-radius:1.5mm; padding:3.5mm 4.5mm; }
table { width:100%; border-collapse:collapse; font-size:8.6pt; }
th, td { text-align:left; padding:1.5mm 2mm; border-bottom:1px solid var(--line); vertical-align:top; }
th { color:var(--muted); font-weight:600; width:38%; white-space:nowrap; }
.two { display:grid; grid-template-columns:1fr 1fr; gap:6mm; }
.small { font-size:8.4pt; color:var(--muted); }
footer { position:absolute; left:18mm; right:18mm; bottom:9mm; display:flex; justify-content:space-between;
  font-size:7.6pt; color:var(--muted); border-top:1px solid var(--line); padding-top:2mm; }
"""


def _stopped_steps(error_kind: str | None) -> list[str] | None:
    """Next steps when something other than the drive ended a full test."""
    return {
        "blocked_full": ["<b>Look in your security software</b> for a message about this app. It may have blocked the app "
                         "from writing to the drive.",
                         "<b>Or run the full test on another computer.</b> This result says nothing about the drive."],
        "files_in_use": ["<b>Close programs that may be reading the drive</b>, such as backup, photo or search programs, or "
                         "wait until a virus scan has finished. Then run the test again."],
        "space_taken": ["<b>Run the test again, and save nothing to the drive meanwhile.</b>",
                        "<b>If it happens again</b>, copy your files off the drive, format it in Windows (this erases it) and "
                        "test it again."],
    }.get(error_kind or "")


def build_html(r: dict, brand: str = "", claimed_gb: float | None = None) -> str:
    r = _normalise(r)
    brand = winio.clean_text(brand)
    a = analyse(r, claimed_gb)
    d = r["drive"]
    quick = r["mode"] == "quick"
    kind = a["kind"]
    tested = r["tested_bytes"]
    reported = a["reported"]
    when = datetime.fromisoformat(r["started"]) if r.get("started") else datetime.now()
    date_s = f"{when.day} {when:%B %Y}"
    card = esc(brand) if brand else "Unbranded or unknown drive"
    claimed_s = f"{claimed_gb:g} GB" if claimed_gb else "Not given"
    n = r.get("samples", 0)

    planned = r.get("planned_bytes") or tested
    small = (f"The label says {claimed_s}, but the drive itself reports only {gb(reported)}" if a["claimed_mismatch"] else "")

    # ---------- verdict box
    vclass = {"pass": "v-good", "fake": "v-bad", "faulty": "v-bad", "not_saving": "v-bad"}.get(kind, "v-warn")
    ignored = r.get("writes_ignored", False)
    if kind == "pass" and not quick:
        head = f"Passed. All {gb(tested)} of storage tested works correctly."
        summ = ("Every byte written to the drive was read back exactly as written. No sign of fake capacity "
                "or faulty memory was found. This doesn’t prove the drive is genuine: see <i>What this means</i>.")
    elif kind == "pass" and a["maybe_fake"]:
        vclass = "v-warn"
        head = f"No problems found in {n} spots checked, but this drive could still be a fake."
        summ = (f"Every spot stored its test data correctly. But the size the drive reports, {gb(reported)}, is a "
                "round figure often seen on fakes, and some fakes can pass a quick test. Don’t rely on this drive "
                "until it has passed a full test.")
    elif kind == "pass":
        head = f"No problems found in {n} spots checked across the whole drive."
        summ = ("Each spot, from the start of the drive to the end, stored its test data correctly, so no sign of "
                "fake capacity was found. A quick test only samples the drive, and a few fakes can pass it, so a full "
                "test is surer. Neither can prove that a drive is genuine: see <i>What this means</i>.")
    elif kind == "partial_pass":
        part = a["part_len"]
        head = f"No problems found, but only {gb(part)} of the {gb(reported)} device was tested."
        summ = ("This drive letter covers only part of the device. The rest is another partition or unformatted "
                "space that Windows can’t reach through it, so it was not tested, and a fake drive could still "
                "pass a test of this part. Nor can any pass prove that a drive is genuine. To test the whole drive, back up its files, reformat it as a single "
                "partition and test it again.")
    elif kind == "fake":
        dg = 1 if quick else 2
        head = f"Not genuine. Only about {gb(a['usable'], dg)} of the {gb(reported)} the drive reports actually stores data."
        if a["wrap"]:
            summ = (f"The drive tells the computer it holds {gb(reported)}, but it really has about "
                    f"{gb(a['usable'], dg)} of memory. Data saved beyond that point starts again from the beginning of "
                    "the drive and silently overwrites data stored earlier. This is the typical behaviour of a counterfeit "
                    "“fake-capacity” drive: a smaller one set up to report a much larger size.")
        elif a["displaced"]:
            summ = (f"The drive tells the computer it holds {gb(reported)}, but it can only keep about "
                    f"{gb(a['usable'], dg)}. When more is saved, older data silently disappears to make room. This is "
                    "a kind of counterfeit “fake-capacity” drive: a smaller one set up to report a much larger size.")
        else:
            summ = (f"The drive tells the computer it holds {gb(reported)}, but data saved beyond roughly "
                    f"{gb(a['usable'], dg)} is silently lost. This is the typical behaviour of a counterfeit "
                    "“fake-capacity” drive: a smaller one set up to report a much larger size.")
    elif kind == "not_saving":
        head = "Faulty. The drive is not saving new data."
        if ignored:
            same = ("exactly the same content as before the test" if quick else
                    "the same content after two different writes, and it was neither")
            summ = ("The drive reported every write as successful, but reading the data back gave "
                    f"{same}: the writes had no effect. This is how many memory cards and USB drives behave after they "
                    "fail. They lock themselves read-only to protect the files already on them, without telling the "
                    "computer.")
        elif a["refused"]:
            summ = ("The drive reported a write error every time the test tried to write to it, and none of the test "
                    "data was kept, not even at the start of the space tested. Failed drives often do this, for "
                    "example after locking themselves read-only.")
        else:
            summ = ("None of the test data written to the drive was kept, not even at the start of the space tested. "
                    "A fake-capacity drive normally stores its first few gigabytes correctly, so this points to a drive "
                    "that has failed and stopped saving data, often by locking itself read-only.")
        if a["could_be_full_fake"]:
            summ += (" It could also be a fake whose real memory is already full of the files on it: see <i>What was "
                     "found</i>.")
    elif kind == "faulty":
        what = f"{r['bad_samples']} of {n} spots checked" if quick else f"{size(r['bad_bytes'])} of the {gb(tested)} tested"
        head = f"Faulty. {what} could not hold data reliably."
        if a["write_stop"]:
            head = ("Faulty. The drive stopped accepting data during the test." if quick else
                    f"Faulty. The drive stopped accepting data after {gb(tested)}." if tested else
                    "Faulty. The drive did not accept any test data.")
        if a["maybe_fake"]:
            why = (f"almost everything from about {gb(a['errors_from'], 1)} onwards failed" if a["errors_from"] is not None else
                   f"the size it reports, {gb(reported)}, is a round figure often seen on fakes" if a["odd_size"] else
                   "everything in the free space failed from one point on" if a["few_tested"] and not a["big_loss"] else
                   "it silently lost a large share of the test data")
            summ = (f"This drive may also be a fake that holds much less than it claims: {why}. "
                    + ("But the drive reported errors there, and fakes usually lose data without any error, so a failing "
                       "drive is more likely. " if a["errors_from"] is not None else
                       "This quick test can’t settle it, because some fakes pass most of a quick test. " if quick else
                       "But files take up most of the drive, so only a few percent of the drive is affected as far as this test "
                       "can tell, and failing memory can do that too. " if a["few_tested"] and not a["big_loss"] else
                       "Failing memory can do this too, so it isn’t proof. ")
                    + (("The test data started about " + gb(a["upper_at"], 1) + " into the drive, so the first part of the "
                        "drive was not tested; if the drive is a fake, its real memory ends before that point. "
                        if a["upper_at"] else
                        "The test could not find out where on the drive its data lay, so the first part of the drive may "
                        "not have been tested. ") if a["upper"] else "")
                    + "Either way, files on this drive may be damaged or lost.")
        elif a["write_stop"] and quick:
            summ = (f"The {r['checked_samples']} spots that were checked held their test data, but the drive then refused to "
                    "be written to. Failing drives do this.")
        elif a["write_stop"]:
            summ = (("Everything written before that was read back correctly. " if tested else "")
                    + "The drive then refused more data, so the test could not go on "
                      f"and the other {gb(max(planned - tested, 0))} of free space was not tested. Failing drives do this. A "
                      "fake that reports errors when its real memory is full could do it too, so this test can’t tell which "
                      "it is.")
        elif a.get("end_only") and not a["short"]:
            summ = ("The data lost or wrong is only at the end of what was tested, in a few percent of the drive. A capacity fake "
                    "loses a much larger share, so this points to worn or faulty memory rather than a fake. Data stored "
                    "there may be corrupted.")
        elif a["short"]:
            summ = ("The test ended before all the free space was filled, so this covers only part of the drive (see "
                    "<i>What was found</i>). Data stored on this drive may be corrupted.")
        elif a["early"]:
            summ = ("The test stopped early because much of the data written could not be read back correctly. Most "
                    "capacity fakes store everything up to their real size and lose everything after it. This drive "
                    "didn’t, so this points to failing or poor-quality memory. Data stored on this drive may be "
                    "corrupted.")
        else:
            summ = ("The data lost or wrong is not in one block at the end of the drive, as it is on most capacity fakes. "
                    "This points to failing or poor-quality memory. Data stored on this drive may be corrupted.")
    elif kind == "incomplete" and a.get("nothing_checked") and r.get("checks"):
        head = "The test stopped before the full check."
        if r["check_lost"]:
            summ = (f"After {gb(r['check_written'])} had been written, {r['check_lost']} of {r['check_spots']} samples "
                    "of that data were already lost, so the drive should not be trusted. Run the test again and let it "
                    "finish for a full result.")
        else:
            summ = (f"After {gb(r['check_written'])} had been written, samples of that data were all still there. That "
                    "doesn’t show the drive is genuine: a fake can hold that much. Run the test again and let it finish.")
    elif kind == "incomplete" and a.get("nothing_checked"):
        head = "The test stopped before any data was checked."
        summ = "No conclusion can be drawn about the drive yet. Run the test again and let it finish."
    elif kind == "incomplete":
        head = "The test stopped before it finished."
        if a.get("fake_so_far") or a.get("bad_so_far"):
            summ = ("Problems were already found in the part that was checked (details below), so the drive "
                    "should not be trusted. Run the test again to completion for a full result.")
        else:
            summ = ("No problems were found in the part that was checked, but the rest of the drive was not "
                    "tested. Run the test again to completion for a reliable result.")
    else:
        head = "The test could not be run."
        summ = esc(r.get("fatal_error") or "Unknown error.")
    if kind == "incomplete" and r.get("fatal_error"):
        summ += f" Reason: {esc(r['fatal_error'])}"
    if small and kind in ("pass", "partial_pass"):
        vclass = "v-warn"
        summ += f" <b>{small}</b>, so it can’t hold what the label promises."
    verdict_label = a["label"]

    # ---------- stat tiles
    checked = r.get("checked_samples", n)
    if kind == "error" or (kind == "incomplete" and a.get("nothing_checked")):
        works, works_k = "—", "Checked and working"
        fails, fails_k = "—", "Checked and failing"
    elif kind == "not_saving" and quick:
        works, works_k = f"0/{checked}", "Spots that saved the test data"
        fails, fails_k = f"{checked}", "Spots where the test data was lost"
    elif kind == "not_saving":
        works, works_k = gb(0), "Test data the drive kept"
        fails, fails_k = size(tested), "Test data written and lost (100%)"
    elif quick and kind in ("pass", "partial_pass"):
        works, works_k = f"{n}/{n}", "Spots that worked"
        fails, fails_k = "0", "Spots that failed"
    elif quick and kind != "fake":
        works, works_k = f"{checked - r['bad_samples']}/{checked}", "Spots checked that worked"
        fails, fails_k = f"{r['bad_samples']}", "Spots that failed"
    else:
        works = a.get("usable_text", "n/a")
        wp = f" ({pct(a['usable'], tested)})" if (a.get("usable") is not None and tested and not quick) else ""
        if a["has_existing"] and kind == "fake":
            wp = " (estimate)"
        works_k = f"Capacity that works{wp}"
        failed = a.get("failed") or 0
        fails = size(failed) if not quick else f"≈ {gb(failed, 1)}"
        fp = f" ({pct(failed, tested)})" if tested and failed and not quick else ""
        fails_k = f"Capacity that fails{fp}"
        if a["early"] and kind == "fake":
            works_k = f"Capacity that works ({pct(a['usable'], reported)})"
            fails, fails_k = f"≈ {gb(failed)}", "Capacity that is missing (estimated)"
        elif kind == "incomplete" or a["early"]:
            works_k = works_k.replace("Capacity that works", "Checked and working")
            fails_k = fails_k.replace("Capacity that fails", "Checked and failing")
    if a["write_stop"] and not quick:
        works_k, fails, fails_k = "Written and read back correctly", gb(max(planned - tested, 0)), "Not tested: writing failed"
    good_cls = "good" if works not in ("n/a", "—") and kind != "error" else ""
    bad_cls = "bad" if kind in ("fake", "faulty", "not_saving") else ""
    if kind == "not_saving":
        good_cls = ""

    # ---------- what was tested
    existing_txt = (f"; {gb(a['existing'])} was already taken by files on the drive, which the app did not change or test"
                    if a["has_existing"] else "")
    if kind == "not_saving" and ignored and not quick:
        covered = (f"a small test file was written twice with different data and read back each time. The test "
                   f"then stopped early, because the drive had kept neither and filling it would not change the "
                   f"result (the drive has {gb(planned)} of free space{existing_txt})")
    elif a["early"] and kind != "incomplete":
        covered = (f"{gb(tested)} was written and checked. The test then stopped early, because many samples of that "
                   f"data could not be read back correctly and filling the rest would not change the result (the drive has {gb(planned)} of free "
                   f"space{existing_txt})")
    elif kind == "incomplete":
        covered = f"{gb(tested)} was checked before the test stopped, out of {gb(planned)} planned"
    elif a["short"]:
        covered = (f"{gb(tested)} was written and checked before the test had to stop, out of {gb(planned)} of free "
                   f"space{existing_txt}")
    elif tested > 0.97 * (d.get("total") or 1):
        covered = f"{gb(tested)} was written and checked, which is all of the drive except a small amount kept free for its file system"
    else:
        covered = (f"{gb(tested)} was written and checked (the drive’s free space, out of {gb(d.get('total'))} in total"
                   f"{existing_txt})")
    if kind == "error":
        what = ("check up to 256 evenly spaced spots across the whole drive, saving and putting back the drive’s "
                "own data at each one" if quick else
                "fill the drive’s free space with test data and read every byte back")
        tested_html = f"""
  <p><b>Nothing was tested.</b> The test stopped before it checked any part of the drive, for the reason
  given above. It was going to {what}.</p>"""
    elif quick:
        tested_html = f"""
  <p>{f'The quick test stopped after checking {checked} of {n} spots spread evenly over the drive.' if checked < n else
      f'The quick test checked {n} evenly spaced spots across the whole drive, from the very start to the very end.'} At each spot it first saved the drive’s existing data, wrote 1 MB of test data, read it back to check it,
  and then put the original data back. Each 4 KB block of test data carried a unique marker recording exactly
  where it was written, which helps
  tell real storage from storage that only pretends to exist.</p>
  <ul>
    {f"<li><b>Only part of the drive covered:</b> the test ended before the other spots were checked.</li>" if checked < n else
     f"<li><b>Only part of the drive covered:</b> this drive letter covers {gb(a['part_len'])} of the {gb(reported)} device; the spots are spread over that part.</li>" if a['partial'] else
     f"<li><b>Whole drive covered:</b> the spots are spread over the full {gb(d.get('partition_length') or d.get('total'))} the drive reports, about one every {gb((d.get('partition_length') or d.get('total') or 0) / max(n, 1), 2)}.</li>"}
    {'' if r.get('cancelled') or r.get('disconnected') or r.get('fatal_error') else '<li><b>Wrap-around check:</b> addresses where data from higher up would reappear on a common type of fake were also read.</li>'}
    <li><b>No shortcuts:</b> the drive was accessed directly, bypassing the computer’s memory cache.</li>
    <li><b>Duration:</b> {duration(r)}, including saving and restoring the original data.</li>
  </ul>"""
    else:
        intro = ("The test first checks that the drive saves data at all, then fills the drive’s free space with test "
                 "data and reads every byte back to check that the drive stored it correctly." if ignored else
                 "The test fills the drive’s free space with test data. Along the way, it checks that what it has "
                 "written so far is still there. When it stops writing, it reads every byte back." if a["early"] or a["short"] or kind == "incomplete" else
                 "The test filled the drive’s free space with test data, then read every byte back to check that the "
                 "drive had stored it correctly.")
        tested_html = f"""
  <p>{intro} Each 4 KB block of test data carried a unique marker recording exactly where it was
  written, which makes it possible to tell real storage from storage that only pretends to exist.</p>
  <ul>
    <li><b>Amount covered:</b> {covered}.</li>
    <li><b>No shortcuts:</b> the computer’s memory cache was bypassed, so every read came from the drive itself.</li>
    <li><b>Duration:</b> {duration(r) if ignored else f"{minutes(r['write_seconds'])} to write the data and {minutes(r['read_seconds'])} to read it back and compare"}.</li>
  </ul>"""

    # ---------- map
    cells = map_cells(r)
    cells_html = "".join(f'<div class="cell c-{c}"></div>' for c in cells)
    used = set(cells)
    legend = []
    if "g" in used: legend.append('<span><span class="sw c-g"></span>Stored and read back correctly</span>')
    if "b" in used: legend.append('<span><span class="sw c-b"></span>Data lost or wrong</span>')
    if "p" in used: legend.append('<span><span class="sw c-p"></span>Some data lost or wrong</span>')
    if "u" in used: legend.append('<span><span class="sw c-u"></span>Not tested</span>')
    marker = ""
    axis_h = ""
    span_bytes = (d.get("partition_length") or d.get("total")) if quick else planned
    # Existing files get a block of their own, to scale unless that would leave too little room for the map.
    files_share = min(max(a["existing"] / ((a["existing"] + (span_bytes or 0)) or 1), 0.015), 0.45) if a["has_existing"] else 0
    if a["has_existing"]:
        legend.append('<span><span class="sw c-x"></span>Existing files (not tested)</span>')
    if (kind == "fake" or (kind == "incomplete" and a.get("fake_so_far"))) and a.get("usable") and span_bytes \
            and not a["displaced"]:
        frac = (a["usable"] if quick or a["wrap"] else r["first_bad_offset"]) / span_bytes
        if a["wrap"]:
            frac -= a["existing"] / span_bytes
        left = min(max(frac * 100 - 0.4, 0), 70)
        # Too close to the start label, or too long to fit between the labels: drop the marker to a second line.
        low = left < 10 or a["has_existing"]
        pos_css = f"left:{left:.1f}%" + (";top:4mm" if low else "")
        marker = f'<span style="{pos_css}">↑ real storage ends here (≈ {gb(a["usable"], 2)})</span>'
        if a["has_existing"]:
            text = f"real storage ends here (≈ {gb(a['usable'], 2)} from the start of the drive)"
            frac = min(max(frac, 0), 1)
            # The text is about 75 mm long and the page 174 mm wide: near the right edge, put it before the arrow.
            if frac * 171 * (1 - files_share) + 75 > 174:
                marker = f'<span style="right:{(1 - frac) * 100:.1f}%;top:4mm">{text} ↑</span>'
            else:
                marker = f'<span style="left:{max(frac * 100 - 0.4, 0):.1f}%;top:4mm">↑ {text}</span>'
        axis_h = "8mm" if low else ""
    map_span = gb(span_bytes)
    if a["has_existing"]:
        map_intro = ("The map shows the drive’s free space, divided into 64 equal sections. The striped block stands for "
                     f"the {gb(a['existing'])} used by existing files. They can be anywhere on the drive, so it is shown "
                     "separately" + (", not to scale" if files_share == 0.45 else ""))
        axis_start = "Start of free space"
    else:
        map_intro = ("The map shows the drive from start to end"
                     + (" (each square stands for a group of the spots checked)" if quick else ", divided into 64 equal sections"))
        axis_start = "Start of drive"
    files_open = '<div class="mapwrap"><div class="free">' if a["has_existing"] else ""
    files_close = (f'</div><div class="files c-x" style="flex:0 0 {files_share * 100:.1f}%"></div></div>'
                   if a["has_existing"] else "")
    map_html = f"""
  <p>{map_intro}.</p>
  {files_open}<div class="cells">{cells_html}</div>
  <div class="axis"{f' style="height:{axis_h}"' if axis_h else ''}><span style="left:0">{axis_start}</span>{marker}<span style="right:0">End ({map_span}{' of free space' if a['has_existing'] else ''})</span></div>{files_close}
  <div class="legend">{''.join(legend)}</div>"""
    if kind == "error":
        map_html = "\n  <p>Nothing, because the test did not get as far as checking the drive.</p>"

    # ---------- findings bullets
    f = []
    if kind in ("pass", "partial_pass"):
        f.append(f"<b>Everything checked out.</b> {'All ' + str(n) + ' spots' if quick else 'Every block'} read back exactly as written.")
        if not r.get("rereads"):
            f.append("<b>No errors were reported</b> by the drive while writing or reading.")
    elif kind == "fake" and a["wrap"]:
        f.append(f"<b>The drive has about {gb(a['usable'])} of real memory.</b> Test data written beyond that point "
                 "started again from the beginning of the drive, overwriting what was stored there. Saving new files can "
                 "destroy older ones without warning.")
        if quick:
            f.append(f"<b>Spots above {gb(a['usable'], 1)} only appeared to work</b>, because each one silently "
                     "overwrote real storage lower down. They are shown as failed.")
        else:
            f.append("<b>Most of the test data was overwritten</b>, including data written near the start of the drive, "
                     "because data written later landed on top of it. That is why the start of the map is red even "
                     "though the real memory is there.")
    elif kind == "not_saving":
        if quick:
            f.append(f"<b>None of the {checked} spots kept the test data.</b>")
            if a["refused"]:
                f.append("<b>Every write was refused.</b> The drive reported a write error each time the test wrote "
                         "to it.")
            if ignored:
                f.append("<b>Same content before and after.</b> At every spot, after test data was written over it, the "
                         "drive still returned exactly the data that was there before the test.")
        elif ignored:
            f.append("<b>Writes had no effect.</b> A test file was written twice with different data. Both times the "
                     "drive read back the same content, and it was neither set of test data.")
        else:
            f.append(f"<b>Nothing written was kept.</b> All {gb(tested)} of test data failed, starting at the very "
                     "first block, with no working area at the start.")
        if a["could_be_full_fake"]:
            f.append(f"<b>One other possibility:</b> existing files already take up {gb(a['existing'])}. On a fake "
                     "drive whose real memory is already full of those files, the free space would fail the same way. "
                     "Emptying the drive and testing again would tell the two apart.")
    elif kind == "fake" and a["displaced"]:
        f.append(f"<b>Older data disappeared as more was written.</b> Of the {gb(tested)} written, only about "
                 f"{gb(a['usable'])} was still there at the end. Samples of the lost data had been read back correctly "
                 "earlier in the test, before newer data was written.")
    elif kind == "fake" and not quick and a["has_existing"]:
        f.append(f"<b>Existing files take up {gb(a['existing'])}</b> and were not tested. In the free space, the "
                 f"first {gb(r['first_bad_offset'])} of test data was stored correctly. Real storage ends at about "
                 f"{gb(a['usable'], 1)} from the start of the drive."
                 + (" The part of the drive before the test data started was not tested." if a["not_at_start"] else ""))
    elif kind == "fake" and not quick and a["not_at_start"] and not a["displaced"]:
        # The test data didn't start at the start of the drive: only the part from there on was tested (V8, V13).
        place, off = r.get("first_bad_place"), r.get("first_bad_offset") or 0
        begin = (place - off) if place is not None and off > 0 and 0 < place <= reported else 0
        if begin >= 64 * 2**20 and place > off:
            f.append(f"<b>Real storage ends at about {gb(a['usable'], 1)}.</b> The test data written from about "
                     f"{gb(begin, 1)} on the drive read back exactly as written, up to there ({gb(off)} of it). The "
                     f"first {gb(begin, 1)} of the drive were not tested.")
        else:       # where the data began isn't known well enough to say how much was tested
            f.append(f"<b>Real storage ends at about {gb(a['usable'], 1)}.</b> The test data did not start at the "
                     "beginning of the drive, so the first part of the drive was not tested.")
    elif kind == "fake" and not quick:
        f.append(f"<b>The first {gb(a['usable'])} works.</b> Every block in this area read back exactly as written.")
        f.append(f"<b>Beyond that, {gb(r['bad_bytes'])} failed.</b> "
                 + ("The drive returned content that did not contain the test data." if r["garbage_sectors"] >= r["aliased_sectors"]
                    else "Data written there reappeared in other places, overwriting earlier data (“wrap-around”)."))
    elif kind == "fake":
        lo, hi = a["usable_range"]
        above = len(r["cells"]) - a["first_bad_index"]
        failed_above = sum(c != "good" for c in r["cells"][a["first_bad_index"]:])
        share = f"all {above}" if failed_above == above else f"{failed_above} of the {above}"
        f.append(f"<b>Real storage ends between {gb(lo)} and {gb(hi)}.</b> Every spot below that worked, and "
                 f"{share} spots above it failed.")
        if r["aliased_sectors"] > r["garbage_sectors"]:
            f.append("<b>The drive starts again from the beginning:</b> test data written high up on the drive "
                     "reappeared lower down, overwriting what was there. Saving new files can destroy older ones "
                     "without warning.")
        else:
            f.append("<b>Data is thrown away:</b> spots above the limit returned content that did not contain the test data.")
    elif kind == "faulty" and a["write_stop"] and quick:
        f.append(f"<b>Writing failed during the test.</b> {r['checked_samples']} of {n} spots were checked, and those held "
                 "their test data.")
    elif kind == "faulty" and a["write_stop"]:
        f.append(f"<b>Writing failed after {gb(tested)}.</b> What was written up to there was read back correctly; nothing "
                 "beyond it was tested." if tested else "<b>No test data could be written.</b>")
    elif kind == "faulty":
        where = ("in the part that was tested" if a["short"] else
                 ("only in the last few percent of the drive" if quick else
                  "only at the end of what was tested, in a few percent of the drive") if a.get("end_only") else
                 "almost all of it from one point in the free space onwards" if a["few_tested"] else
                 f"almost all from about {gb(a['errors_from'], 1)} onwards" if a["errors_from"] is not None else
                 # after an early stop, most of the drive wasn't tested, so nothing is known about its end
                 "" if a["early"] else
                 "not in one block at the end of the drive")
        lost = (f"{r['bad_samples']} of {n} spots" if quick else
                f"{size(r['bad_bytes'])} of the {gb(tested)} written before the test stopped" if not where else
                f"{size(r['bad_bytes'])} of the test data")
        f.append(f"<b>Data was lost or wrong in {lost}</b>{', ' + where if where else ''}.")
    if r["write_errors"] or r["read_errors"]:
        f.append(f"<b>The drive reported {r['write_errors']} write error(s) and {r['read_errors']} read error(s).</b>")
    elif kind in ("fake", "faulty", "not_saving"):
        f.append("<b>The drive gave no warning.</b> Every write was reported as successful, so a camera, phone or "
                 "computer would have no way of knowing data was being lost.")
    if r["aliased_sectors"] and not a["wrap"] and kind in ("fake", "faulty", "not_saving"):
        f.append(f"<b>Data mix-ups:</b> {r['aliased_sectors']:,} pieces of data came back from the wrong place on the "
                 f"drive (about {size(r['aliased_sectors'] * 4096)} in all). Files saved to those places could open "
                 "with the wrong contents, or not open at all.")
    if a["upper"]:
        if a["upper_at"]:
            f.append(f"<b>The test data did not start at the beginning of the drive.</b> Windows put it about "
                     f"{gb(a['upper_at'], 1)} into the drive, and none of it was kept. So the part of the drive before "
                     f"that was not tested, and if this is a fake, its real memory ends before {gb(a['upper_at'], 1)}.")
        else:
            f.append("<b>Nothing written was kept, but the test could not find out where on the drive the data lay.</b> "
                     "It may not have started at the beginning of the drive, so the first part of the drive may not "
                     "have been tested.")
    if a["early"] and kind in ("fake", "faulty", "not_saving"):
        f.append(f"<b>The test stopped early</b>, after writing {gb(tested)}. Samples showed that much of it could not be "
                 "read back correctly, so the rest of the map is marked as not tested.")
    # Mixed-up blocks are the main loss only if they make up half of it; a few among much else say nothing about
    # whether earlier data survived.
    mixed_up = r["aliased_sectors"] > 0 and \
        r["aliased_sectors"] * 4096 >= 0.5 * max(r["bad_bytes"] - r.get("read_errors", 0) * 4 * 2**20, 0)
    if kind == "fake" and not quick and not a["wrap"] and not a["displaced"]:
        f.append("<b>Earlier data survived.</b> The working area stayed intact after "
                 + ("more data was written." if a["early"] else "the rest of the drive was filled.")
                 if not mixed_up else
                 "<b>Earlier data was overwritten</b> as the drive filled up.")
    if a["partial"] and kind != "partial_pass":
        f.append(f"<b>Only part of the drive was tested:</b> this drive letter covers {gb(a['part_len'])} of the "
                 f"{gb(reported)} device.")
    if r.get("disconnected"):
        f.append("<b>The drive was disconnected</b> (or the reader stopped responding) during the test, so the "
                 "rest of the drive was not checked. This is not counted against the drive.")
    if quick and r.get("unreadable_samples"):
        f.append(f"<b>{r['unreadable_samples']} spot(s) could not be read at all</b>, so no test data was written there.")
    if quick and r.get("unsteady_samples"):
        f.append(f"<b>{r['unsteady_samples']} spot(s) gave different data each time they were read</b>, so no test data was "
                 "written there.")
    for note in r.get("notes", [])[:6]:
        f.append(esc(note))
    if small:
        f.append(f"<b>{small}.</b> If the label really says that, the drive is smaller than it was sold as.")
    if a["wrap"] and not quick and a["has_existing"]:
        f.append("<b>Your existing files have probably been overwritten.</b> On this kind of fake, data written beyond the "
                 "real memory replaces what was stored first, which is usually the files already there. Check the "
                 "important ones.")
    elif a["displaced"] and kind == "fake" and a["has_existing"]:
        f.append("<b>Your existing files may be damaged or gone</b>, because older data is lost first. Check the "
                 "important ones.")
    elif kind == "fake" and not quick and a["has_existing"] and not mixed_up:
        if a["files_beyond"]:
            part = "Nearly all" if a["files_beyond"] > 0.95 * a["existing"] else f"About {gb(a['files_beyond'])}"
            f.append(f"<b>Some of your existing files are probably damaged.</b> {part} of the {gb(a['existing'])} they "
                     "take up appears to be beyond the real storage. Check that the important ones still open.")
        else:
            f.append("<b>Your existing files may already be damaged</b> if any of them were saved beyond the real "
                     "storage. Check that the important ones still open.")
    findings = "".join(f"<li>{x}</li>" for x in f)
    # The page has a fixed height and cuts off what doesn't fit, so a long list gets smaller text.
    lines = sum(len(re.sub(r"<[^>]+>", "", x)) // 110 + 1 for x in f)
    dense = " dense2" if lines > 15 else " dense" if lines > 10 else ""

    # ---------- what it means / next steps
    if kind == "fake":
        about = gb(a["usable"], 0 if a["usable"] >= 2e9 else 2)
        risk = (f"""new files look saved, but once more than about {about} has been stored, older photos, videos
  and files are silently lost or corrupted, and the drive’s record of its files can be damaged too.""" if a["displaced"] else
                f"""the drive will seem to work normally until about {about}
  has been stored. After that, new photos, videos or files will appear to save but will be corrupted or empty when
  opened, and the drive’s record of its files can be damaged, putting earlier files at risk too.""")
        means = f"""
  <p>The drive is not what it claims to be: a genuine drive stores data across its full reported capacity, and
  this one stores {rough_share(a['usable'], reported)} of it.</p>
  <ul>
    {'<li><b>A suspiciously round size.</b> The drive reports exactly ' + f"{reported:,}" + f' bytes ({reported // 2**20:,} MiB), a round figure typical of tampered drives. Genuine drives usually report slightly less than their label.</li>' if a['round_size'] else ''}
    {'' if a['displaced'] else f"<li><b>Real storage of about {about}.</b> Counterfeits are made from smaller, cheaper memory than the label says.</li>"}
    <li><b>Silent data loss.</b> A failing genuine drive normally reports errors or becomes read-only. This drive accepts data and quietly loses it, which is how fake-capacity cards and USB drives behave.</li>
  </ul>
  <div class="callout"><b>The practical risk:</b> {risk}</div>"""
        steps = ["<b>Stop using the drive for anything you want to keep.</b>",
                 "<b>Ask the seller for a refund</b> and report the listing as counterfeit. Keep this report, the packaging and proof of purchase as evidence.",
                 (f"<b>Optionally, contact {esc(brand.split()[0])}’s customer support</b> with photos of the drive and packaging; they can confirm whether it is genuine." if brand else
                  "<b>Optionally, contact the brand’s customer support</b> with photos of the drive and packaging; they can confirm whether it is genuine."),
                 "<b>Buy replacements from authorised retailers</b>, be wary of prices far below the usual market price, and test new cards and USB drives before trusting them."]
        aside = "The drive could be reformatted to use only its real capacity, but memory used in counterfeits is often low quality, so this is not recommended for anything important."
    elif kind == "not_saving":
        saved_note = ("cannot be saved: the drive refuses writes, so the camera, phone or computer is likely to show "
                      "an error" if a["refused"] else
                      "is lost, even though the camera, phone or computer shows it as saved")
        undo_note = ("Deleting files or formatting the drive will most likely fail with an error too."
                     if a["refused"] else
                     "Deleting files or formatting the drive appears to work, but changes nothing: the files are back "
                     "the next time the drive is inserted.")
        means = f"""
  <p>The drive has most likely reached the end of its life or developed a fault. Many cards and USB drives respond to this by
  becoming permanently read-only: files already on the drive can still be read, but nothing new is saved. {undo_note}</p>
  <div class="callout"><b>The practical risk:</b> anything saved to this drive, such as new photos, videos or files,
  {saved_note}. The files already on it can usually still
  be copied off.</div>"""
        steps = ["<b>Copy the files you need off the drive now</b>, while they can still be read, and check the copies open.",
                 "<b>Stop using the drive.</b> Formatting or repair tools can’t make it save data again.",
                 "<b>If it is under warranty, contact the seller or manufacturer</b> for a replacement, with this report as evidence."]
        aside = ("To confirm it yourself: delete a file from the drive, safely remove the drive and insert it again. If the "
                 "file is back, the drive is read-only.")
    elif kind in ("faulty", "pass") and a["maybe_fake"]:
        signs = ""
        by_errors = a["errors_from"] is not None
        if by_errors:
            signs += (f"<li><b>Almost everything from about {gb(a['errors_from'], 1)} onwards failed.</b> Fakes fail like "
                      "this above their real size. But they usually do it silently, and this drive reported errors, as "
                      "failing drives do.</li>")
        if a["odd_size"] or (not quick and suspicious_size(reported)):
            signs += (f"<li><b>A suspiciously round size.</b> The drive reports exactly {reported:,} bytes "
                      f"({reported // 2**20:,} MiB), a round figure typical of tampered drives. Genuine drives usually "
                      "report slightly less than their label.</li>")
        if a["big_loss"]:
            signs += ("<li><b>A large share of the data was silently lost.</b> Some fakes keep only the newest data, "
                      "up to their real size, and lose the rest.</li>")
        ts = a.get("tail_share")
        if a["big_loss"] and ts is not None and ts < 0.9 and not quick and not by_errors:
            tail = tested - r["first_bad_offset"]
            signs += (f"<li><b>Not quite everything after the first loss was lost.</b> A fake normally loses nearly all "
                      f"of what is written past its real size. Here {int(ts * 100)}% of the {gb(tail)} written after the "
                      f"first loss, at about {gb(r.get('first_bad_place') or r['first_bad_offset'], 1)}, was lost and "
                      f"{size(max(tail - r['bad_bytes'], 0))} survived. That is why this says “possibly fake” rather than "
                      "“not genuine”: the pattern is common to fakes, but a failing drive can lose data in a similar "
                      "way.</li>")
        if a["upper"]:
            signs += ("<li><b>Nothing was kept from one point on.</b> The test data did not start at the beginning of "
                      "the drive, and none of it was kept, so the test cannot say how much the drive really holds "
                      "below that point.</li>")
        if a["few_tested"] and not a["big_loss"]:
            signs += ("<li><b>Everything failed from one point in the free space onwards.</b> That is how most fakes behave. "
                      f"But files fill most of the drive, so only {gb(tested)} could be tested.</li>")
        if quick and not by_errors:
            signs += ("<li><b>Some fakes can pass a quick test.</b> They use their small real memory for whatever is "
                      "written first or last. A quick test writes too little to fill it; a full test does.</li>")
        means = f"""
  <p>{'Parts of the drive do not store data reliably. The memory may be failing, or' if kind == 'faulty' else
      'The spots checked all work, but'} the drive may hold much less than it claims. {'These signs are' if signs.count('<li>') > 1 else 'This is'} not proof:</p>
  <ul>{signs}</ul>
  <div class="callout"><b>The practical risk:</b> if it is a fake, files saved after its real memory is full look
  saved but are lost, and no recovery software or service can bring back data that was never stored.</div>"""
        steps = ["<b>Copy anything important off the drive first</b> and check the copies open. Save nothing new to it."]
        full = ("with <i>Delete all files on the drive first</i> ticked. This erases the drive, then fills it to show "
                "how much it really holds. It stops early if much of the data goes missing; a genuine drive that is very "
                "large and slow can take days.")
        if kind == "pass":
            steps += [f"<b>Once your files are safe, run a full test</b> {full}",
                      "<b>If the full test fails, ask the seller for a refund</b>, with that report as evidence."]
        else:
            steps += ["<b>Stop using the drive for anything you want to keep.</b>",
                      "<b>Ask the seller for a refund or replacement</b>, with this report as evidence."]
            if quick and not by_errors:
                steps.append(f"<b>Optionally, to find out if it is a fake, run a full test</b> once your files are safe, {full}")
            if a["upper"]:
                steps.append("<b>To find out how much it really holds</b>, once your files are safe, unplug the drive, "
                             "plug it in again, close other programs using it and run the full test again. Windows may then "
                             "start the test data at the beginning of the drive.")
        aside = ("If files are already missing, recover what you can before anything else. Don’t run repair tools, "
                 "format the drive or test it again until then: they all write to it.")
    elif kind == "faulty":
        means = f"""
  <p>{'The drive refuses to store data it should have room for' if a['write_stop'] else
      'Parts of the drive’s memory do not store data reliably'}. This usually means the memory is wearing out, was
  damaged, or is of poor quality.{' A quick test can’t rule out every kind of fake.' if quick else ''}</p>
  <div class="callout"><b>The practical risk:</b> files stored on this drive may be silently corrupted. Problems
  like this often get worse over time.</div>"""
        steps = ["<b>Copy anything important off the drive</b> and check the copies open correctly.",
                 "<b>Stop using the drive for anything you want to keep.</b>",
                 "<b>If it is under warranty, contact the seller or manufacturer</b> for a replacement, with this report as evidence."]
        aside = "A drive that has failed once is likely to fail again, even after reformatting."
    elif kind == "partial_pass":
        means = f"""
  <p>The part of the drive that was tested ({gb(a['part_len'])}) works correctly. The remaining
  {gb(reported - (a['part_len'] or 0))} could not be reached through this drive letter, so this result can’t rule
  out a fake drive: on a fake, the missing storage is usually at the end of the drive.</p>
  <div class="callout"><b>Why this happens:</b> memory cards used in a Raspberry Pi, camera or other device are often
  split into several partitions, and Windows only gives a drive letter to the ones it can read. A drive that was
  reformatted to its real size after being found to be fake looks the same.</div>"""
        steps = ["<b>Back up anything important</b> from the drive, including the parts Windows can’t read, using the device it came from.",
                 "<b>Reformat the drive as a single partition</b>, for example with Windows Disk Management or the SD Association’s SD Card Formatter.",
                 "<b>Run the test again</b> to check the whole drive."]
        aside = ""
    elif kind == "pass":
        means = f"""
  <p>{'The drive stores data across all of the space tested.' if not quick else 'The spots checked work right up to the end of the drive’s reported capacity.'}
  No sign of fake capacity was found, and no faulty memory was detected{' in the spots checked' if quick else ''}.</p>
  <div class="callout"><b>A pass doesn’t prove the drive is genuine.</b> Some counterfeits really hold what they claim,
  but use slower or lower-quality memory that may wear out sooner. This test can’t detect those: it checks whether data
  is stored correctly, not who made the drive, how fast it should be or how long it will last.</div>"""
        steps = ["<b>The drive can be used normally</b>, unless you have other reasons to doubt it."]
        if small:
            steps = [f"<b>Check the label again.</b> If it does say {claimed_s}, ask the seller for a refund or a drive of the "
                     "right size, with this report as evidence."]
        if quick:
            steps.append("<b>For a more thorough check, run a full test</b>, which checks all the free space (it takes much longer).")
        steps += ["<b>Keep backups</b> of important photos and files. All flash memory wears out eventually.",
                  "<b>If something else seems wrong</b>, such as a price far below the usual, poor packaging or a drive much "
                  "slower than its label says, ask the brand’s customer support whether it is genuine."]
        aside = ""
    elif kind == "incomplete":
        means = """<p>Because the test did not finish, this report only describes the part of the drive that was checked.</p>"""
        steps = ["<b>Run the test again</b> and let it finish, keeping the drive connected and the computer awake."]
        steps = _stopped_steps(r.get("error_kind")) or steps
        if r.get("disconnected"):
            steps.append("<b>If the drive keeps disconnecting</b>, try another USB port or card reader. A drive that "
                         "drops out on its own can also be a sign of a faulty or fake drive.")
        aside = ""
    else:
        means = "<p>No conclusion can be drawn about the drive, because the test could not run.</p>"
        if r.get("error_kind") == "blocked":
            steps = ["<b>Use the full test instead.</b> It writes ordinary files, so security software rarely "
                     "stops it, and you don’t need to change any settings.",
                     "<b>If you want the quick test anyway</b>, follow <i>My security software warns about the "
                     f"app</i> in the instructions at {HOME_URL}: allow only the official download, kept in a "
                     "protected folder such as Program Files, and remove the permission again after testing."]
        elif r.get("error_kind") == "policy":
            steps = ["<b>Ask whoever manages this computer</b> (for example your workplace or school IT team) "
                     "whether writing to memory cards and USB drives can be allowed.",
                     "<b>Or test the drive on another computer</b>, such as a home PC."]
        elif r.get("error_kind") == "pc_full":
            steps = ["<b>Free up some space on this PC</b> (for example empty the Recycle Bin, or delete large "
                     "downloads you no longer need), then run the quick test again.",
                     "<b>Or use the full test</b>, which doesn't need any space on the PC."]
        elif r.get("error_kind") == "in_use":
            steps = ["<b>Close everything using the drive</b>: File Explorer windows, photo programs and open "
                     "documents. Then start the test again."]
        elif _stopped_steps(r.get("error_kind")):
            steps = _stopped_steps(r.get("error_kind"))
        else:
            steps = ["<b>Check the drive is inserted properly</b> and not write-protected, then try again.",
                     "<b>If it keeps happening</b>, try another USB port or card reader, or the other type of test."]
        aside = ""
    if r.get("backup_kept"):
        aside = ""
        restore = ("<b>Don’t use, delete files from or reformat the drive yet.</b> Some of its original data is still "
                   "saved on this PC. Keep the drive, open the app and choose <i>Yes</i> when it offers to put the "
                   "data back.")
        if r.get("error_kind") == "blocked":
            steps = [restore,
                     "<b>Putting the data back needs the direct access that was blocked.</b> If you downloaded the app "
                     "from the official release page, allow it in your security software for now (see <i>My security "
                     f"software warns about the app</i> in the instructions at {HOME_URL}), put the data back, then "
                     "remove the permission.",
                     "<b>After that, test the drive with the full test</b>, which security software rarely stops."]
        else:
            steps = [restore] + [x for x in steps if "can be used normally" not in x]
        summ += (" <b>Important: some of the drive’s original data has not been put back yet. Don’t use or "
                 "reformat the drive until it has; see the next steps.</b>")
        if vclass == "v-good":
            vclass = "v-warn"
    steps_html = "".join(f"<li>{s}</li>" for s in steps)

    # ---------- technical table
    left = [("Reported size", f"{reported:,} bytes"),
            ("Partition size" if a["partial"] else "Volume size",
             f"{(a['part_len'] if a['partial'] else d.get('total', 0)):,} bytes"),
            ("File system", esc(d.get("filesystem")) or "n/a"),
            ("Tested", f"{tested:,} bytes" + (f" in {r.get('checked_samples', n)} spots" if quick else "")),
            ("Failed", f"{r['bad_bytes']:,} bytes" + (f" ({r['bad_samples']} spots)" if quick else ""))]
    mixups = (f"Yes: the drive starts again from the beginning after about {gb(a['usable'])}" if a["wrap"] and a.get("usable") else
              "Yes: the drive starts again from the beginning" if a["wrap"] else
              f"{r['aliased_sectors']:,} pieces came back from the wrong place" if r["aliased_sectors"] else "None found")
    if a["has_existing"]:
        left.insert(3, ("Used by existing files", f"{a['existing']:,} bytes"))
    right = [("Write / read errors", f"{r['write_errors']} / {r['read_errors']}"),
             ("Writes ignored", "Yes: content unchanged after writing") if ignored else ("Data mix-ups", mixups),
             ("Avg. write speed", mbps(r["write_speed"])),
             ("Avg. read speed", mbps(r["read_speed_good"] or r["read_speed"]) + (" (working area)" if r["read_speed_good"] and r["bad_bytes"] else "")),
             ("Device", esc(" ".join(x for x in (d.get("vendor"), d.get("product")) if x)) or "n/a")]
    tbl = lambda rows: "".join(f"<tr><th>{k}</th><td>{v}</td></tr>" for k, v in rows)

    if quick:
        method = ("The quick test uses the same general approach as other tools for checking cards and USB drives: it samples spots "
                  "spread over the whole drive. The drive was locked for "
                  "exclusive use (no administrator rights needed), the original data at each spot was read twice and saved to "
                  "the computer, one block was written back unchanged to check writes are allowed, test data stamped with a unique "
                  "run identifier and its position was written to every spot, then all spots were read back directly (no cache) and "
                  "compared byte for byte, and against the saved original data to spot writes the drive ignored. Finally "
                  "the original data was restored, highest spots first, and each spot read back to confirm it. Because it samples the drive, a quick test can miss "
                  "small faulty areas between spots, and fakes that only fail once their real memory is full; the full "
                  "test checks all free space.")
    else:
        method = ("The full test uses the same general approach as other tools for checking cards and USB drives: it writes test data to "
                  "all free space and reads it all back. It first writes a small test file "
                  "twice, with different data, to check the drive saves anything at all. Every 4 KB block of test data was "
                  "stamped with a unique test-run identifier and its position, written to files filling the drive’s free space, then "
                  "read back with the system cache disabled and compared byte for byte. While filling the drive, the test also "
                  "re-reads samples of what it has written, and stops filling if at least a quarter (and 1 GB) is gone. "
                  "A failed block carrying another block’s stamp "
                  "means data is being overwritten; one with no valid stamp means it was never stored. Speeds may be limited by the "
                  "card reader, so they are not used as evidence. The app doesn’t change files already on the drive, unless you chose to delete them.")
    if kind == "error":
        method = ("This describes how the test normally works; this time it stopped before checking the drive. "
                  + method)
    method += f" Report produced by {APP_NAME} {__version__}."

    footer_l = f"{APP_NAME} report · {card} · {date_s}"
    claim_txt = f" (label says {claimed_s})" if claimed_gb else ""

    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'"><title>Flash Memory Test Report</title><style>{CSS}</style></head>
<body>
<section class="page{dense}">
  <header class="top">
    <p class="eyebrow">SD card and USB drive test</p>
    <h1>Flash Memory Test Report</h1>
    <div class="meta">Drive: <b>{card}</b>{esc(claim_txt)} &nbsp;·&nbsp; Tested <b>{date_s}</b> &nbsp;·&nbsp; {'Quick test (sampled)' if quick else 'Full write and read-back test'}</div>
  </header>
  <div class="verdict {vclass}"><div class="label">Verdict: {esc(verdict_label)}</div>
    <div class="head">{head}</div><p>{summ}</p></div>
  <div class="stats">
    <div class="stat"><div class="v">{claimed_s if claimed_gb else '—'}</div><div class="k">Capacity on the label</div></div>
    <div class="stat"><div class="v">{gb(reported)}</div><div class="k">Capacity the drive reports to the computer</div></div>
    <div class="stat {good_cls}"><div class="v">{works}</div><div class="k">{works_k}</div></div>
    <div class="stat {bad_cls}"><div class="v">{fails}</div><div class="k">{fails_k}</div></div>
  </div>
  <h2>What was tested</h2>{tested_html}
  <h2>What was found</h2>{map_html}
  <ul style="margin-top:3mm">{findings}</ul>
  <footer><span>{footer_l}</span><span>Page 1 of 2</span></footer>
</section>
<section class="page">
  <h2 style="margin-top:0">What this means</h2>{means}
  <h2>Recommended next steps</h2><ol class="steps">{steps_html}</ol>
  {f'<p class="small">{aside}</p>' if aside else ''}
  <h2>Technical details</h2>
  <div class="two"><table>{tbl(left)}</table><table>{tbl(right)}</table></div>
  <h2>About the method</h2><p class="small">{method}</p>
  <footer><span>{footer_l}</span><span>Page 2 of 2</span></footer>
</section>
</body></html>"""


# ----------------------------------------------------------------- pdf
def find_edge() -> str | None:
    # Only the system-wide install: never a copy found in a user-writable folder or on PATH, and
    # the Program Files folders come from Windows itself, not from changeable environment variables.
    for base in (winio.known_folder(0x2A), winio.known_folder(0x26)):   # Program Files (x86), Program Files
        if base:
            p = os.path.join(base, "Microsoft", "Edge", "Application", "msedge.exe")
            if os.path.isfile(p):
                return p
    return None


def html_to_pdf(html_path: str, pdf_path: str) -> bool:
    """Print with Edge. Edge sometimes quits without printing (e.g. while security software or Windows is busy
    with the card just tested), so wait and try again, up to three times in all."""
    _remove_old_profiles()
    for wait in (0, 3, 10):
        time.sleep(wait)
        if _edge_print(html_path, pdf_path):
            return True
    return False


def _remove_old_profiles() -> None:
    """Edge profiles left behind by earlier runs (Edge was still using them when the app tidied up)."""
    for p in glob.glob(os.path.join(tempfile.gettempdir(), "fmt-edge-*")):
        try:
            if os.path.isdir(p) and not os.path.islink(p) and not os.path.isjunction(p) \
                    and time.time() - os.path.getmtime(p) > 86400:
                shutil.rmtree(p, ignore_errors=True)
        except OSError:
            pass


def _edge_print(html_path: str, pdf_path: str) -> bool:
    edge = find_edge()
    if not edge:
        return False
    uri = pathlib.Path(os.path.abspath(html_path)).as_uri()
    # Edge is only run with its sandbox on (the app refuses to run as administrator).
    try:
        if os.path.exists(pdf_path):
            os.remove(pdf_path)
    except OSError:
        return False                      # an old file that can't be replaced must not pass for a new one
    profile = tempfile.mkdtemp(prefix="fmt-edge-")
    proc = None
    t0 = time.time()
    outcome = "not started"
    ok = False
    log = _edge_log_open()
    try:
        proc = subprocess.Popen([edge, "--headless=new", "--disable-gpu", "--no-first-run", "--disable-extensions",
                                 f"--user-data-dir={profile}", "--no-pdf-header-footer", "--enable-logging=stderr",
                                 f"--print-to-pdf={pdf_path}", uri],
                                stdin=subprocess.DEVNULL, stdout=log or subprocess.DEVNULL,
                                stderr=log or subprocess.DEVNULL, cwd=profile, creationflags=0x08000000)
        code = proc.wait(timeout=EDGE_TIMEOUT)
        outcome = f"exit code {code}"
        # On some PCs msedge.exe hands the job to another Edge process and exits at once, so the PDF only
        # appears later. Wait for it (and leave the profile alone until then: Edge is still using it).
        exited = time.time() - t0
        ok = _wait_for_pdf(pdf_path, min(t0 + EDGE_TIMEOUT, time.time() + EDGE_AFTER_EXIT))
        if ok and time.time() - t0 > exited + 1:
            outcome = f"exit code {code} after {exited:.1f} s, PDF finished later"
    except OSError as e:
        outcome = f"could not start Edge ({winio.describe(e)})"
    except subprocess.TimeoutExpired:
        outcome = "timed out"
        _kill_tree(proc.pid)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass
    finally:
        for _ in range(10):               # Edge's helper processes may hold the profile for a moment
            shutil.rmtree(profile, ignore_errors=True)
            if not os.path.exists(profile):
                break
            time.sleep(0.5)
        if log:
            log.write(f"--- {datetime.now():%Y-%m-%d %H:%M:%S}: {outcome} after {time.time() - t0:.1f} s, "
                      f"{'PDF made' if ok else 'no PDF'}\n".encode())
            log.close()
    return ok


EDGE_LOG = "edge-print.log"
EDGE_TIMEOUT = 90                      # seconds for one print attempt, including waiting for the PDF
EDGE_AFTER_EXIT = 20                   # how long the PDF may take to appear once msedge.exe has exited


def _pdf_complete(path: str) -> int | None:
    """The PDF's size if it is all there (starts with the PDF header and ends with its end marker)."""
    try:
        size = os.path.getsize(path)
        if size < 1000:
            return None
        with open(path, "rb") as f:
            head = f.read(5)
            f.seek(max(0, size - 1024))
            tail = f.read()
        return size if head == b"%PDF-" and b"%%EOF" in tail else None
    except OSError:
        return None


def _wait_for_pdf(path: str, deadline: float) -> bool:
    """True once the PDF is complete and has stopped changing, or False at the deadline."""
    last = None
    while True:
        size = _pdf_complete(path)
        if size is not None and size == last:
            return True
        last = size
        if time.time() >= deadline:
            return False
        time.sleep(0.25)


def _edge_log_open():
    """Edge's own messages go to a small log next to the app's data, so a failed PDF can be explained.
    Only the most recent runs are kept."""
    try:
        path = os.path.join(winio.app_data_folder(), EDGE_LOG)
        if os.path.exists(path) and os.path.getsize(path) > 256 * 1024:
            os.replace(path, path + ".old")
        return open(path, "ab")
    except OSError:
        return None


def _kill_tree(pid: int) -> None:
    """End Edge and every helper process it started."""
    system = winio.known_folder(0x25) or r"C:\Windows\System32"            # CSIDL_SYSTEM
    try:
        subprocess.run([os.path.join(system, "taskkill.exe"), "/PID", str(pid), "/T", "/F"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20, creationflags=0x08000000)
    except (OSError, subprocess.TimeoutExpired):
        pass


# Shown on screen only when the PDF couldn't be made, so people know how to get one; never printed.
PDF_HINT = """<style>
.pdf-hint { width:210mm; margin:6mm auto 0; padding:3.5mm 4.5mm; border-radius:1.5mm; background:#fdf6e7;
  border-left:4px solid #b7791f; font-family:"Segoe UI", Arial, sans-serif; font-size:10pt; color:#1f2937; }
@media screen { html, body { background:#e5e7eb; } .page { margin:6mm auto; background:#fff;
  box-shadow:0 1px 4px rgba(0,0,0,.15); } }
@media print { .pdf-hint { display:none; } }
</style>
<div class="pdf-hint"><b>This report is a web page, because the PDF version couldn’t be made on this computer.</b>
To save it as a PDF, open your browser’s Print option (Ctrl+P), choose <i>Save as PDF</i> or
<i>Microsoft Print to PDF</i> as the printer, and set the paper size to A4. This note won’t be printed.</div>
"""


def reports_folder() -> str:
    p = os.path.join(winio.documents_folder(), "Flash Tester Reports")
    os.makedirs(p, exist_ok=True)
    return p


def save_report(result: dict, brand: str = "", claimed_gb: float | None = None,
                folder: str | None = None) -> tuple[str, dict]:
    """Write the PDF (or HTML if Edge is unavailable) plus raw JSON. Returns (path, analysis)."""
    folder = folder or reports_folder()
    a = analyse(result, claimed_gb)
    stamp = datetime.fromisoformat(result["started"]).strftime("%Y-%m-%d %H%M") if result.get("started") else \
        datetime.now().strftime("%Y-%m-%d %H%M")
    kind = "quick test" if result["mode"] == "quick" else "full test"
    brand = winio.clean_text(brand).strip()
    name = re.sub(r'[<>:"/\\|?*]+', "", f"{stamp} {brand or 'Drive'} ({kind}) - {a['label']}").strip()[:120]
    name = name.rstrip(". ")                       # Windows drops these from the end of file names
    raw_dir = os.path.join(folder, "Raw data")
    os.makedirs(raw_dir, exist_ok=True)
    base_name, k = name, 2
    while any(os.path.exists(x) for x in (os.path.join(folder, name + ".pdf"), os.path.join(folder, name + ".html"),
                                          os.path.join(raw_dir, name + ".json"))):
        name = f"{base_name} ({k})"
        k += 1
    # The card's own file names and serial number stay private: they aren't needed to read the result.
    saved = dict(result, drive={k2: v for k2, v in result["drive"].items() if k2 not in ("entries", "serial", "volume_serial", "label")})
    with open(os.path.join(raw_dir, name + ".json"), "x", encoding="utf-8") as f:
        json.dump({"brand": brand, "claimed_gb": claimed_gb, "verdict": a["label"], "result": saved}, f, indent=1)

    page = build_html(result, brand, claimed_gb)
    fd, tmp_html = tempfile.mkstemp(prefix="fmt-report-", suffix=".html")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(page)
    pdf = os.path.join(folder, name + ".pdf")
    if html_to_pdf(tmp_html, pdf):
        os.remove(tmp_html)
        return pdf, a
    html_out = os.path.join(folder, name + ".html")
    with open(html_out, "x", encoding="utf-8") as f:
        f.write(page.replace("<body>", "<body>\n" + PDF_HINT, 1))
    os.remove(tmp_html)
    return html_out, a
