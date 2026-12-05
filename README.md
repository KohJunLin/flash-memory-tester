# Flash Memory Tester

A Windows desktop app that checks SD cards and USB drives for **fake capacity** and **faulty memory**,
then saves a two-page A4 PDF report written for non-technical readers.

## Using it

1. Double-click `dist\FlashMemoryTester.exe` (no Python needed).
2. Pick the card, optionally type what its label says (brand/model and capacity), and choose a test:
   - **Quick test** (about 2–5 minutes): checks 256 spots spread across the whole card and puts the
     original data back afterwards. Needs administrator permission; Windows asks when you start it.
   - **Full test** (every byte; roughly 30 min to 2 h for a 32 GB card): fills the free space with test
     data and reads it all back. Files on the card are kept, unless you tick *Delete all files on the card
     first* so the whole card is tested.
3. Press **Start test**. The PC is kept awake, a live map shows good and bad areas, and the PDF report
   opens automatically at the end.

Reports are saved in `Documents\Flash Tester Reports` (raw results as JSON in its `Raw data` subfolder).
If a quick test is interrupted (power cut, card pulled out), the card's original data stays saved in
`%LOCALAPPDATA%\FlashMemoryTester`, and the app offers to put it back the next time it starts.

## How it works

Every 4 KB block of test data is stamped with a unique run ID and its own position. When the data is
read back (bypassing the Windows cache), a block that does not match tells us that the data was either
**never stored** (no valid stamp: the usual fake-card behaviour) or **overwritten by data meant for
another position** (wrap-around). The verdict is:

| Verdict | Meaning |
|---|---|
| Passed | Everything read back exactly as written |
| Not genuine (fake capacity) | Storage works up to a point, then (almost) everything above it fails |
| Faulty | Errors scattered across the card |
| Test incomplete | Cancelled or interrupted; the report covers what was checked |

The PDF is printed by Microsoft Edge (built into Windows). If Edge is missing, the report is saved as HTML.

## Building

```powershell
powershell -ExecutionPolicy Bypass -File .\build.ps1
```

This creates `.venv`, installs PyInstaller and writes `dist\FlashMemoryTester.exe`.

## Development checks

```powershell
.\.venv\Scripts\python.exe -m tests.engine_smoke "$env:TEMP\fmt-engine"
.\.venv\Scripts\python.exe -m tests.sample_reports "$env:TEMP\fmt-samples"
```

`engine_smoke` runs the full test against a folder with a simulated fake card. `sample_reports`
renders the report for passed, fake (full and quick) and faulty results.

## Layout

- `flashtester/winio.py`: Windows API access (drives, unbuffered I/O, volume locking)
- `flashtester/engine.py`: full and quick tests
- `flashtester/report.py`: verdict logic and the HTML/PDF report
- `flashtester/app.py`: the window
- `tools/make_icon.py`: draws the app icon
