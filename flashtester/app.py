"""Tkinter front end: pick a card, choose quick/full test, watch progress, get a PDF report."""
from __future__ import annotations

import argparse
import ctypes
import os
import queue
import re
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk

from . import APP_NAME, __version__, engine, report, winio

COLORS = {"untested": "#d5dbe3", "written": "#8fb3d9", "good": "#2f855a", "bad": "#c0392b", "partial": "#d69e2e"}
VERDICT_COLORS = {"pass": "#2f855a", "partial_pass": "#b7791f", "fake": "#c0392b", "faulty": "#c0392b",
                  "not_saving": "#c0392b",
                  "incomplete": "#b7791f", "error": "#b7791f"}
ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
# The quick test runs as the signed-in user (no administrator rights): Windows lets the user lock a
# removable card and read/write it directly through its drive letter.
QUICK_TEST_ENABLED = True


def keep_awake(on: bool):
    try:
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if on else 0))
    except Exception:
        pass


def fmt_time(sec: float) -> str:
    sec = int(sec)
    if sec < 60:
        return "under a minute"
    h, m = divmod(sec // 60, 60)
    return f"{h} h {m} min" if h else f"{m} min"


class App(tk.Tk):
    def __init__(self, args):
        super().__init__()
        self.title(APP_NAME)
        self.configure(bg="#ffffff")
        self._set_icon()
        self._style()

        self.drives: list[winio.DriveInfo] = []
        self.events: queue.Queue = queue.Queue()
        self.cancel = threading.Event()
        self.worker: threading.Thread | None = None
        self._offering = False               # a restore question is on screen
        self.cells: list[str] = []
        self.phase_total = 0
        self.phase_name = ""
        self.last_report: str | None = None
        self.drive_mask = None
        self.closing = False

        quick = QUICK_TEST_ENABLED and (args.quick or not args.full)
        self.mode = tk.StringVar(value="quick" if quick else "full")
        self.wipe = tk.BooleanVar(value=False)
        self.brand = tk.StringVar(value=args.brand or "")
        self.capacity = tk.StringVar(value=args.capacity or "")
        self.drive_choice = tk.StringVar()

        self._build()
        self.refresh_drives(select=args.drive)
        self.update_idletasks()
        w = max(self.winfo_reqwidth(), int(self.winfo_fpixels("1i") * 8.4))
        h = self.winfo_reqheight()
        self.minsize(w, h)
        self.geometry(f"{w}x{h}")
        self.after(150, self._pump)
        self.after(3000, self._watch_drives)
        self.after(400, self._check_backups)
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        # Only autostart on the exact drive asked for; never fall back to another one.
        if QUICK_TEST_ENABLED and args.autostart and args.drive and \
                any(d.letter == args.drive.upper() for d in self.drives):
            self.after(800, self.start)

    # ------------------------------------------------------------ layout
    def _set_icon(self):
        base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        ico = os.path.join(base, "assets", "icon.ico")
        if os.path.exists(ico):
            try:
                self.iconbitmap(default=ico)
            except tk.TclError:
                pass

    def _style(self):
        st = ttk.Style(self)
        try:
            st.theme_use("vista")
        except tk.TclError:
            pass
        base = ("Segoe UI", 10)
        st.configure(".", font=base, background="#ffffff")
        st.configure("TFrame", background="#ffffff")
        st.configure("TLabel", background="#ffffff", foreground="#1f2937")
        st.configure("TRadiobutton", background="#ffffff")
        st.configure("TCheckbutton", background="#ffffff")
        st.configure("Title.TLabel", font=("Segoe UI Semibold", 17), foreground="#1e3a5f")
        st.configure("Sub.TLabel", foreground="#5b6472")
        st.configure("Section.TLabel", font=("Segoe UI Semibold", 11), foreground="#1e3a5f")
        st.configure("Hint.TLabel", foreground="#5b6472", font=("Segoe UI", 9))
        st.configure("Warn.TLabel", foreground="#9a5b00", font=("Segoe UI", 9))
        st.configure("Verdict.TLabel", font=("Segoe UI Semibold", 13))
        st.configure("Accent.TButton", font=("Segoe UI Semibold", 10), padding=(16, 6))
        st.configure("TButton", padding=(10, 4))

    def _section(self, parent, text):
        ttk.Label(parent, text=text, style="Section.TLabel").pack(anchor="w", pady=(14, 4))

    def _build(self):
        outer = ttk.Frame(self, padding=(22, 16, 22, 16))
        outer.pack(fill="both", expand=True)
        self.outer = outer

        ttk.Label(outer, text=APP_NAME, style="Title.TLabel").pack(anchor="w")
        ttk.Label(outer, text="Checks SD cards and USB drives for fake capacity and faulty memory, "
                              "then writes a PDF report.", style="Sub.TLabel").pack(anchor="w")

        # Packed first so it always keeps its place at the bottom, whatever appears above it.
        ttk.Label(outer, text=f"Version {__version__}", style="Hint.TLabel").pack(side="bottom", anchor="e")

        # card
        self._section(outer, "1.  Card or USB drive to test")
        row = ttk.Frame(outer)
        row.pack(fill="x")
        self.drive_box = ttk.Combobox(row, textvariable=self.drive_choice, state="readonly")
        self.drive_box.pack(side="left", fill="x", expand=True)
        self.drive_box.bind("<<ComboboxSelected>>", lambda e: self._update_drive_info())
        self.refresh_btn = ttk.Button(row, text="Refresh", command=self.refresh_drives)
        self.refresh_btn.pack(side="left", padx=(8, 0))
        self.drive_info = ttk.Label(outer, text="", style="Hint.TLabel")
        self.drive_info.pack(anchor="w", pady=(4, 0))
        self.drive_warn = ttk.Label(outer, text="", style="Warn.TLabel", wraplength=740)
        self.drive_warn.pack(anchor="w")

        # label
        self._section(outer, "2.  What does its label or packaging say?  (optional, used in the report)")
        row = ttk.Frame(outer)
        row.pack(fill="x")
        ttk.Label(row, text="Brand and model").pack(side="left")
        self.brand_entry = ttk.Entry(row, textvariable=self.brand, width=34)
        self.brand_entry.pack(side="left", padx=(8, 18))
        ttk.Label(row, text="Capacity").pack(side="left")
        self.cap_entry = ttk.Entry(row, textvariable=self.capacity, width=7)
        self.cap_entry.pack(side="left", padx=(8, 4))
        ttk.Label(row, text="GB").pack(side="left")

        # mode
        self._section(outer, "3.  Type of test")
        self.quick_rb = ttk.Radiobutton(outer, text="Quick test: usually 1–5 minutes" if QUICK_TEST_ENABLED else
                                        "Quick test: not available in this version", value="quick",
                                        variable=self.mode, command=self._update_mode,
                                        state="normal" if QUICK_TEST_ENABLED else "disabled")
        self.quick_rb.pack(anchor="w")
        ttk.Label(outer, text="Checks 256 spots spread over the whole drive, from start to end, and puts the "
                              "original data back. Finds most capacity fakes; a full test is surer. Files on the drive are kept."
                  if QUICK_TEST_ENABLED else
                  "Turned off while it is being made safer. Use the full test, which checks every byte.",
                  style="Hint.TLabel", wraplength=740).pack(anchor="w", padx=(22, 0))
        self.full_rb = ttk.Radiobutton(outer, text="Full test: checks every byte", value="full",
                                       variable=self.mode, command=self._update_mode)
        self.full_rb.pack(anchor="w", pady=(6, 0))
        self.full_hint = ttk.Label(outer, text="", style="Hint.TLabel", wraplength=740)
        self.full_hint.pack(anchor="w", padx=(22, 0))
        self.wipe_cb = ttk.Checkbutton(outer, text="Delete all files on the drive first, so the whole drive is tested",
                                       variable=self.wipe, command=self._update_drive_info)
        self.wipe_cb.pack(anchor="w", padx=(22, 0), pady=(2, 0))

        # actions
        row = ttk.Frame(outer)
        row.pack(fill="x", pady=(16, 0))
        self.start_btn = ttk.Button(row, text="Start test", style="Accent.TButton", command=self.start)
        self.start_btn.pack(side="left")
        self.cancel_btn = ttk.Button(row, text="Cancel", command=self.request_cancel, state="disabled")
        self.cancel_btn.pack(side="left", padx=(8, 0))
        self.folder_btn = ttk.Button(row, text="Open reports folder", command=self.open_folder)
        self.folder_btn.pack(side="right")

        # progress
        self._section(outer, "Progress")
        self.phase_lbl = ttk.Label(outer, text="Ready.")
        self.phase_lbl.pack(anchor="w")
        self.bar = ttk.Progressbar(outer, mode="determinate", maximum=1000)
        self.bar.pack(fill="x", pady=(4, 2))
        self.detail_lbl = ttk.Label(outer, text="", style="Hint.TLabel")
        self.detail_lbl.pack(anchor="w")
        self.map_h = int(self.winfo_fpixels("0.85i"))
        self.canvas = tk.Canvas(outer, height=self.map_h, bg="#ffffff", highlightthickness=0)
        self.canvas.pack(fill="x", pady=(8, 2))
        self.canvas.bind("<Configure>", lambda e: self._draw_map())
        leg = ttk.Frame(outer)
        leg.pack(anchor="w")
        for key, text in (("untested", "Not yet tested"), ("written", "Written"), ("good", "Works"),
                          ("partial", "Some data lost or wrong"), ("bad", "Fails")):
            c = tk.Canvas(leg, width=12, height=12, bg="#ffffff", highlightthickness=0)
            c.create_rectangle(1, 1, 11, 11, fill=COLORS[key], outline="")
            c.pack(side="left", padx=(0, 4))
            ttk.Label(leg, text=text, style="Hint.TLabel").pack(side="left", padx=(0, 14))

        # result
        res = ttk.Frame(outer)
        res.pack(fill="x", pady=(12, 0))
        self.verdict_lbl = ttk.Label(res, text="", style="Verdict.TLabel", wraplength=560)
        self.verdict_lbl.pack(side="left", anchor="w")
        self.report_btn = ttk.Button(res, text="Open report", command=self.open_report)
        self._update_mode()

    # ------------------------------------------------------------ drives
    def selected_drive(self) -> winio.DriveInfo | None:
        i = self.drive_box.current()
        return self.drives[i] if 0 <= i < len(self.drives) else None

    def refresh_drives(self, select: str | None = None):
        prev = select or (self.selected_drive().letter if self.selected_drive() else None)
        self.drives = winio.list_removable_drives()
        self.drive_mask = ctypes.windll.kernel32.GetLogicalDrives()
        self.drive_box["values"] = [d.describe() for d in self.drives]
        if not self.drives:
            self.drive_choice.set("")
            self.drive_box.set("No removable cards or USB drives found. Insert one that opens in File Explorer, then press Refresh.")
        else:
            idx = next((i for i, d in enumerate(self.drives) if prev and d.letter == prev.upper()), 0)
            self.drive_box.current(idx)
        self._update_drive_info()

    def _watch_drives(self):
        if not self.busy():
            mask = ctypes.windll.kernel32.GetLogicalDrives()
            if mask != self.drive_mask:
                self.refresh_drives()
        self.after(3000, self._watch_drives)

    def drive_problem(self, d: winio.DriveInfo) -> str | None:
        """A reason this drive can't be tested at all, or None."""
        if d.letter in winio.app_drive_letters():
            return (f"This app is running from {d.letter}: (or keeps its files there), so it can’t test that drive. "
                    "Copy FlashMemoryTester.exe to your PC, for example the Desktop, and run it from there.")
        if d.write_protected:
            return ("This drive is write-protected. If it is a full-size SD card, slide the small lock switch on its "
                    "side towards the metal contacts, then remove and reinsert it and press Refresh.")
        return None

    def drive_caution(self, d: winio.DriveInfo) -> str | None:
        """Something worth knowing before testing this drive, or None."""
        if d.partly_covered:
            return (f"{d.letter}: covers only {winio.fmt_gb(d.reach)} of this "
                    f"{winio.fmt_gb(d.disk_size)} device. The rest (another partition or unformatted space) "
                    "may not be tested, so a fake drive could still pass.")
        return None

    def _update_drive_info(self):
        d = self.selected_drive()
        if not d:
            self.drive_info.config(text="")
            self.drive_warn.config(text="")
            self._update_mode()
            return
        self.drive_warn.config(text=self.drive_problem(d) or self.drive_caution(d) or "")
        files = len(d.entries)
        txt = f"{winio.fmt_gb(d.free)} free of {winio.fmt_gb(d.total)}"
        if d.disk_size:
            txt += f"  ·  device reports {d.disk_size:,} bytes"
        if files:
            txt += f"  ·  {files} file(s)/folder(s) on the drive"
        self.drive_info.config(text=txt)
        self._update_mode()

    def _update_mode(self):
        d = self.selected_drive()
        full = self.mode.get() == "full"
        self.wipe_cb.configure(state="normal" if full and not self.busy() else "disabled")
        if d:
            space = d.total if (self.wipe.get() or not d.entries) else d.free
            fast, slow = space / 30e6 + space / 60e6, space / 8e6 + space / 18e6
            msg = (f"Writes test data to all {'of the drive' if space == d.total else 'free space'} "
                   f"({winio.fmt_gb(space)}) and reads it all back. Expect roughly {fmt_time(fast)} to "
                   f"{fmt_time(slow)}, depending on the drive’s speed; most large fakes are found sooner.")
            if d.entries and not self.wipe.get():
                msg += " Only free space is tested; the app doesn’t change files already on the drive, but " \
                       "copy them somewhere else first: on some fakes, new data overwrites them."
        else:
            msg = "Writes test data to all free space and reads it all back. Slow, but checks everything. Most large " \
                  "fakes are found sooner."
        self.full_hint.config(text=msg)

    # ------------------------------------------------------------ backups from interrupted quick tests
    def _check_backups(self):
        """Offer to put back card data saved by interrupted quick tests, one at a time, newest first.
        Restoring runs in the background so the window stays responsive."""
        if self.busy() or self._offering:
            return
        self._offering = True
        try:
            self._offer_backups()
        finally:
            self._offering = False

    def _offer_backups(self):
        pending = engine.pending_backups()
        if pending and not QUICK_TEST_ENABLED:
            messagebox.showinfo(APP_NAME, "An earlier quick test was interrupted, and the data it saved from the drive "
                                f"is still in:\n{winio.app_data_folder()}\n\nThis version can’t put it back. "
                                "If the drive works normally, you can delete that folder.")
            return
        for meta in pending:
            if meta.get("_busy"):
                messagebox.showinfo(APP_NAME, "Data saved from a drive by an interrupted quick test can’t be opened right "
                                    "now. Another program may be using it. It is kept: start the app again later, and "
                                    "don’t use that drive until its data is back.\n\nNo drive can be tested until then. If "
                                    "this keeps happening after restarting the PC, and you don’t need that data, delete "
                                    f"this file:\n{meta['_json']}")
                continue
            if not meta.get("_valid"):
                # Old format (earlier versions) or damaged: never write it to a card.
                if messagebox.askyesno(APP_NAME, "Data saved from a drive by an interrupted quick test can’t be put back "
                                       "(it is from an older version of the app, or damaged).\n\n"
                                       "Delete it? (Choose No to keep it in "
                                       f"{winio.app_data_folder()}.)", icon="warning", default="no"):
                    engine.discard_backup(meta)
                continue
            when = winio.clean_text(str(meta.get("created", "")).replace("T", " "))[:20]
            label = winio.clean_text(str(meta.get("label") or "no label"))[:40]
            ans = messagebox.askyesnocancel(
                APP_NAME,
                f"A quick test of drive {meta['letter']}: ({label}, {winio.fmt_gb(meta['length'])}) "
                f"started {when} was stopped before all of the drive’s original data was put back.\n\n"
                "Yes: put it back now. Insert that card or USB drive first. Only spots that still hold the "
                "test’s data are changed, so nothing else on it is overwritten.\n"
                "No: delete the saved data instead (the app asks again before deleting it).\n"
                "Cancel: not now. The data is kept, and the app asks again next time.", icon="warning")
            if ans is None:
                continue
            if ans is False:
                if messagebox.askyesno(
                        APP_NAME, "Permanently delete this saved data?\n\nIt is the only copy of what was on those parts of "
                        "the drive, and files on the drive may be damaged without it. Delete it only if you have "
                        "reformatted the drive or don’t need its files.", icon="warning", default="no"):
                    engine.discard_backup(meta)
                continue
            self._start_restore(meta)
            return                          # the rest are offered when this one has finished
        if pending:
            self.refresh_drives()

    def _start_restore(self, meta):
        def emit(kind, **data):
            self.events.put((kind, data))

        def work():
            try:
                ok, msg = engine.restore_backup(
                    meta, progress=lambda k, n: emit("log", text=f"Putting back spot {k} of {n}…"))
            except Exception as e:  # noqa: BLE001
                ok, msg = False, winio.describe(e)
            emit("restored", ok=ok, msg=msg)

        self._set_inputs(False)
        self.cancel_btn.config(state="disabled")
        self._on_phase(f"Putting the original data back on {meta['letter']}:", 0)
        self.worker = threading.Thread(target=work, daemon=True)
        self.worker.start()

    def _on_restored(self, ok, msg):
        self.worker = None
        self.bar.stop()
        self._set_inputs(True)
        self.phase_lbl.config(text="Ready.")
        self.detail_lbl.config(text="")
        (messagebox.showinfo if ok else messagebox.showerror)(APP_NAME, msg)
        if self.closing:
            self.destroy()
            return
        if ok:
            self._check_backups()           # any others
        else:
            self.refresh_drives()

    def _pending_for(self, d: winio.DriveInfo) -> bool:
        """Saved data from an earlier quick test may belong to this card, also if it now has another letter."""
        def mine(m):
            if str(m.get("letter", "")).upper() == d.letter.upper():
                return True
            return m.get("length") == d.partition_length and any(
                m.get(k) and m.get(k) == getattr(d, k) for k in ("serial", "volume_serial"))
        return any(m.get("_busy") or m.get("_valid") and mine(m) for m in engine.pending_backups())

    # ------------------------------------------------------------ running
    def busy(self) -> bool:
        return self.worker is not None and self.worker.is_alive()

    def _claimed(self) -> float | None:
        s = self.capacity.get().strip().lower().replace("gb", "").strip()
        # 1,000 is a thousand, 1,5 is one and a half
        s = re.sub("[.,]", "", s) if re.fullmatch(r"[1-9]\d{0,2}([.,]\d{3})+", s) else s.replace(",", ".")
        if not s:
            return None
        try:
            v = float(s)
            return v if 0 < v < 100000 else None
        except ValueError:
            return None

    def start(self):
        if self.busy() or self._offering:
            return
        d = self.selected_drive()
        if not d:
            messagebox.showwarning(APP_NAME, "Insert a card or USB drive, then press Refresh and pick it from the list.")
            return
        if self.capacity.get().strip() and self._claimed() is None:
            messagebox.showwarning(APP_NAME, "The capacity should be a number of GB, for example 32.")
            return
        # re-read the drive in case the card was swapped since the list was refreshed
        fresh = winio.get_drive_info(d.letter)
        if fresh is None:
            messagebox.showwarning(APP_NAME, f"Drive {d.letter}: is no longer available. Insert it again and press Refresh.")
            self.refresh_drives()
            return
        d = fresh
        problem = self.drive_problem(d)
        if problem:
            messagebox.showwarning(APP_NAME, problem)
            return
        mode = self.mode.get()

        if mode == "quick" and not QUICK_TEST_ENABLED:
            return
        if QUICK_TEST_ENABLED and self._pending_for(d):
            messagebox.showwarning(APP_NAME, "Original data saved by an earlier quick test of this drive (or of "
                                             f"drive {d.letter}:) hasn’t been put back yet. Put it back (or delete "
                                             "it) before testing again.")
            self._check_backups()
            return

        wipe = mode == "full" and self.wipe.get() and d.has_files

        # confirmation
        lines = [f"Test drive {d.letter}:  {d.label or '(no label)'}  ·  {winio.fmt_gb(d.total)}  ·  {d.device_name}", ""]
        caution = self.drive_caution(d)
        if caution:
            lines += ["Note: " + caution, ""]
        if mode == "quick":
            lines += ["The quick test locks the drive for a few minutes. Close any windows or programs using it.",
                      "Files on the drive are kept: the original data at each test spot is saved on this PC first and "
                      "put back afterwards. If any can’t be replaced, copy them first anyway: a faulty drive or a rare kind of "
                      "fake can still lose files.",
                      "Do not remove the drive until the test has finished. If it is interrupted, the app offers to "
                      "put the data back the next time it starts."]
        else:
            if wipe:
                n = f"{len(d.entries)} FILE(S) AND FOLDER(S)" if d.entries else "FILES"
                lines += [f"ALL {n} ON {d.letter}: WILL BE PERMANENTLY DELETED.", ""]
            elif d.has_files:
                lines += ["FIRST COPY ANY FILES YOU NEED FROM THE DRIVE. The app doesn’t change them, but on some fakes, "
                          "filling the free space overwrites the files already there. Nothing can prevent that or bring "
                          "them back.", ""]
            lines += ["The drive’s free space will be filled with test data, which is removed again at the end.",
                      "Do not remove the drive until the test has finished. The computer will be kept awake."]
        lines += ["", "Start the test?"]
        if not messagebox.askyesno(APP_NAME, "\n".join(lines), icon="warning" if mode == "full" and d.has_files else "question"):
            return
        if wipe:
            names = f" ({', '.join(d.entries[:5])}{'…' if len(d.entries) > 5 else ''})" if d.entries else ""
            if not messagebox.askyesno(APP_NAME, f"Last check: permanently delete everything on {d.letter}:{names}?",
                                       icon="warning", default="no"):
                return
        # The dialogs can stay open indefinitely: make sure it's still the same card.
        if not d.same_card(winio.get_drive_info(d.letter)) or not winio.is_testable_removable(d.letter):
            messagebox.showwarning(APP_NAME, f"Drive {d.letter}: changed while you were deciding (removed or "
                                             "swapped). Nothing was started. Check the drive and try again.")
            self.refresh_drives()
            return

        self.cancel.clear()
        self.cells = []
        self._draw_map()
        self.verdict_lbl.config(text="")
        self.report_btn.pack_forget()
        self._set_inputs(False)
        keep_awake(True)
        self.run_brand, self.run_claimed = self.brand.get().strip(), self._claimed()

        def emit(kind, **data):
            self.events.put((kind, data))

        if mode == "quick":
            test = engine.QuickTest(d, emit, self.cancel)
        else:
            test = engine.FullTest(d, emit, self.cancel, wipe_first=wipe)

        def work():
            result = test.run()
            emit("phase", name="Creating the report", total=0)
            try:
                path, analysis = report.save_report(result.to_dict(), self.run_brand, self.run_claimed)
                emit("finished", result=result, path=path, analysis=analysis)
            except Exception as e:  # noqa: BLE001
                try:                                   # the result still counts, even without a report file
                    analysis = report.analyse(result.to_dict(), self.run_claimed)
                except Exception:  # noqa: BLE001
                    analysis = None
                emit("finished", result=result, path=None, analysis=analysis,
                     error=winio.describe(e) or type(e).__name__)

        self.phase_lbl.config(text="Starting…")
        self.worker = threading.Thread(target=work, daemon=True)
        self.worker.start()

    def request_cancel(self):
        if not self.busy():
            return
        if messagebox.askyesno(APP_NAME, "Stop the test? A report of the part already checked will still be created."):
            self.cancel.set()
            self.cancel_btn.config(state="disabled")
            self.phase_lbl.config(text="Stopping safely, please wait…")

    def _set_inputs(self, enabled: bool):
        st = "normal" if enabled else "disabled"
        for w in (self.refresh_btn, self.brand_entry, self.cap_entry, self.full_rb, self.start_btn):
            w.config(state=st)
        self.quick_rb.config(state=st if QUICK_TEST_ENABLED else "disabled")
        self.drive_box.config(state="readonly" if enabled else "disabled")
        self.cancel_btn.config(state="disabled" if enabled else "normal")
        self._update_mode()

    # ------------------------------------------------------------ events
    def _pump(self):
        try:
            while True:
                kind, data = self.events.get_nowait()
                try:
                    getattr(self, f"_on_{kind}", lambda **k: None)(**data)
                except Exception as e:  # noqa: BLE001 - one failed update must not freeze the window for good
                    if self.closing and kind in ("finished", "restored"):
                        self.destroy()
                        return
                    self.detail_lbl.config(text=f"The window could not be updated ({winio.describe(e) or type(e).__name__}).")
        except queue.Empty:
            pass
        except tk.TclError:
            return                              # the window has been closed
        self._fit_height()
        try:
            self.after(150, self._pump)
        except tk.TclError:
            pass

    def _fit_height(self):
        """Grow the window when its content grows (a verdict, a warning), so nothing is cut off."""
        try:
            if self.state() == "zoomed":
                return
            need = self.winfo_reqheight()
            min_w, min_h = self.minsize()
            if need > min_h:
                self.minsize(min_w, need)
            if self.winfo_height() < need:
                self.geometry(f"{self.winfo_width()}x{need}")
        except tk.TclError:
            pass

    def _on_phase(self, name, total):
        self.phase_name, self.phase_total = name, total
        self.phase_lbl.config(text=name + "…")
        self.bar.config(mode="indeterminate" if not total else "determinate")
        if not total:
            self.bar.start(12)
        else:
            self.bar.stop()
            self.bar["value"] = 0
        self.detail_lbl.config(text="")
        self.phase_t0 = time.time()

    def _on_progress(self, done, total, speed):
        self.bar["value"] = done / total * 1000 if total else 0
        left = (total - done) / speed if speed else 0
        self.detail_lbl.config(text=f"{winio.fmt_gb(done)} of {winio.fmt_gb(total)}  ·  {speed / 1e6:.1f} MB/s  ·  "
                                    f"about {fmt_time(left)} left in this step")

    def _on_cells(self, cells):
        self.cells = list(cells)
        self._draw_map()

    def _on_cell(self, index, status):
        if index < len(self.cells):
            self.cells[index] = status
            self._draw_cell(index)

    def _on_log(self, text):
        self.detail_lbl.config(text=text)

    def _on_finished(self, result, path, analysis, error=None):
        self.worker = None
        keep_awake(False)
        self.bar.stop()
        self.bar.config(mode="determinate")
        self.bar["value"] = 1000 if result.completed else self.bar["value"]
        self._set_inputs(True)
        self.refresh_drives()
        self.last_report = path
        if analysis:
            kind = analysis["kind"]
            text = {"pass": "Passed: no storage problems found. This doesn’t prove the drive is genuine (see the report).",
                    "partial_pass": "Passed for the part tested, but only part of the drive could be reached.",
                    "fake": f"Not genuine: only about {winio.fmt_gb(analysis.get('usable'), 1)} of the drive actually works.",
                    "faulty": "Faulty: parts of the drive do not store data reliably.",
                    "not_saving": "Faulty: the drive is not saving new data (it has likely locked itself read-only). "
                                  "Copy off any files you need.",
                    "incomplete": ("Stopped: the drive was disconnected during the test." if result.disconnected else
                                   "Test incomplete: see the report for what was checked."),
                    "error": "The test could not run (the reason is shown in a message box and in the report)."}[kind]
            color = VERDICT_COLORS[kind]
            if analysis.get("maybe_fake"):
                if kind == "pass":
                    text, color = "No problems found, but the drive could still be a fake: see the report.", "#b7791f"
                else:
                    text = "Faulty, and possibly a fake: see the report."
            elif analysis.get("claimed_mismatch") and kind == "pass":
                text, color = "No storage problems found, but the drive is smaller than its label says: see the report.", "#b7791f"
            elif analysis.get("write_stop"):
                text = "Faulty: the drive stopped accepting data. See the report."
            elif kind == "partial_pass":
                text += " This doesn’t prove the drive is genuine."
            self.verdict_lbl.config(text=text, foreground=color)
            if kind == "error" and result.fatal_error:
                messagebox.showwarning(APP_NAME, f"The test could not run.\n\n{result.fatal_error}")
        if getattr(result, "backup_kept", False):
            self.verdict_lbl.config(text="Some of the drive’s original data could not be put back yet.",
                                    foreground=VERDICT_COLORS["error"])
            messagebox.showwarning(APP_NAME, "Some of the drive’s original data could not be put back, so it is "
                                             "still saved on this PC. Don’t use or reformat the drive yet.\n\n"
                                             "The app will now offer to put it back. If that fails too, see the "
                                             "report for why, fix that, and restart the app to try again.")
            self.after(200, self._check_backups)
        self.phase_lbl.config(text="Finished." if result.completed else "Stopped.")
        self.detail_lbl.config(text=f"Report saved to {path}" if path else f"The report could not be created: {error}")
        if path:
            self.report_btn.pack(side="right")
        self._fit_height()
        if path:
            self.open_report()
        if self.closing:
            self.destroy()

    # ------------------------------------------------------------ map
    def _geometry(self):
        n = len(self.cells)
        w = max(self.canvas.winfo_width(), 200)
        cols = 64 if n > 128 else 32
        rows = max((n + cols - 1) // cols, 1)
        gap = 2
        cw = (w - gap * (cols - 1)) / cols
        ch = min(max((self.map_h - gap * (rows - 1)) / rows, 6), self.map_h / 3)
        return cols, cw, ch, gap

    def _draw_map(self):
        self.canvas.delete("all")
        if not self.cells:
            self.canvas.create_text(4, self.map_h // 2, anchor="w", fill="#8a94a3", font=("Segoe UI", 9),
                                    text="A map of the drive appears here during the test.")
            return
        for i in range(len(self.cells)):
            self._draw_cell(i)

    def _draw_cell(self, i):
        cols, cw, ch, gap = self._geometry()
        r, c = divmod(i, cols)
        x, y = c * (cw + gap), r * (ch + gap)
        self.canvas.delete(f"c{i}")
        self.canvas.create_rectangle(x, y, x + cw, y + ch, fill=COLORS.get(self.cells[i], "#ccc"),
                                     outline="", tags=f"c{i}")

    # ------------------------------------------------------------ misc
    def open_report(self):
        if self.last_report and os.path.exists(self.last_report):
            self._open(self.last_report)

    def open_folder(self):
        self._open(report.reports_folder())

    def _open(self, path):
        try:
            os.startfile(path)
        except OSError:
            messagebox.showinfo(APP_NAME, f"Windows could not open this, but it is saved here:\n{path}")

    def _on_close(self):
        if not self.busy():
            self.destroy()
            return
        if messagebox.askyesno(APP_NAME, "A test is running. Stop it and close the app?\n\n"
                                         "The app will close once the test has stopped safely."):
            self.closing = True
            self.cancel.set()
            self.phase_lbl.config(text="Stopping safely… the app will close when done.")


def main(argv=None):
    p = argparse.ArgumentParser(prog="FlashMemoryTester")
    p.add_argument("--drive")
    p.add_argument("--quick", action="store_true")
    p.add_argument("--full", action="store_true")
    p.add_argument("--brand")
    p.add_argument("--capacity")
    p.add_argument("--autostart", action="store_true")
    args = p.parse_args(argv)
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("FlashMemoryTester")
    except Exception:
        pass
    if winio.is_admin():
        # Nothing here needs administrator rights, and running elevated would let other programs
        # steer an elevated process through the user's own folders.
        _alert("Please start Flash Memory Tester normally, not as administrator. "
               "It doesn't need administrator rights.\n\nIf you did start it normally, this computer runs every "
               "program as administrator. Use a standard Windows account or another computer instead.")
        return
    # One copy at a time: two copies could test the same card, or handle each other's saved card data.
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.restype = ctypes.c_void_p
    mutex = k32.CreateMutexW(None, False, r"Local\FlashMemoryTester-single-instance")
    if mutex and ctypes.get_last_error() == 183:          # ERROR_ALREADY_EXISTS
        _alert("Flash Memory Tester is already open. Use the window that is already running.")
        return
    App(args).mainloop()


def _alert(text: str) -> None:
    root = tk.Tk()
    root.withdraw()
    messagebox.showwarning(APP_NAME, text, parent=root)
    root.destroy()


if __name__ == "__main__":
    main(sys.argv[1:])
