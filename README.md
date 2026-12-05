# Flash Memory Tester

A Windows desktop app that checks SD cards and USB drives for **fake capacity** and **faulty memory**,
then saves a two-page A4 PDF report written for non-technical readers.

## Requirements

| | Needed |
|---|---|
| Operating system | Windows 10 or 11, 64-bit. Python is not needed; it is built into the `.exe`. |
| PDF reports | Microsoft Edge (included with Windows 10 and 11). Without it, reports are saved as HTML. |
| Permissions | None for the full test. The quick test needs an administrator account (Windows asks for permission). |
| Card connection | A card reader or USB port where the card shows up as a **removable drive with a drive letter**. |
| Card format | A readable file system (FAT32, exFAT or NTFS). Unformatted (RAW) or write-protected cards can't be tested. |
| Space on the PC | About 50 MB for the app and its temporary files, plus 256 MB free on the system drive during a quick test (for the backup of the card's data). |
| Memory and CPU | Any PC that runs Windows 10 or 11. The app uses under 100 MB of RAM. |

Notes:
- The app is meant for **SD/microSD cards and USB flash drives**. External hard drives and SSDs are
  out of scope: Windows reports them as *fixed* disks, so the app doesn't list them (your main drive
  can never be picked by mistake). Some card readers also report as fixed and won't show up.
- The app won't test the drive it is running from, or a drive holding its temporary files or reports.
- The full test only tests **free space**. To test the whole card, empty it first or tick
  *Delete all files on the card first*.
- Test speed depends on the card and the reader. A USB 2.0 port or reader caps a card at about 35 MB/s.
- The `.exe` isn't code-signed, so the first time you run it Windows SmartScreen may say
  *Windows protected your PC*. Click **More info → Run anyway**. Some antivirus programs also
  flag self-extracting Python apps; building it yourself with `build.ps1` gives an identical program.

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
| Passed for the part tested | No errors, but the partition covers less than 90% of the card, so the rest wasn't tested |
| Not genuine (fake capacity) | Storage works up to a point, then (almost) everything above it fails, or the card wraps around and overwrites its own start |
| Faulty | Errors scattered across the card |
| Faulty (not saving data) | Nothing written was kept, not even at the start: the card has failed, usually by silently locking itself read-only |
| Test incomplete | Cancelled, card disconnected, or interrupted; the report covers only what was actually checked |

The PDF is printed by Microsoft Edge (built into Windows). If Edge is missing, the report is saved as HTML.

What the app handles:
- **Card pulled out or reader stops responding** mid-test: reported as *Test incomplete*, never as fake.
  A quick test that was interrupted offers to restore the card's data next time.
- **Write-protected cards** (SD lock switch): refused up front with a clear message.
- **Unreadable spots** during a quick test: skipped and counted as bad instead of stopping the test.
- **Wrap-around fakes**: the full test catches any wrap size; the quick test also probes for
  wrap-around at power-of-two sizes (the common kind).
- **Card swapped after picking it**: drive details are re-read when you press Start.
- **Failed cards that ignore writes** (read-only without reporting it): the full test first writes a small
  file twice with different data; if both read back the same and neither is the test data, it stops within
  seconds. The quick test compares failed spots with their saved original data.
- **Cards that already hold files**: the full test can only use free space, so the report shows where that
  starts and adds the space taken by files to the real-capacity estimate. If files fill most of the card, a
  fake whose real memory is already full can look like a read-only card; the report says so.

## Known limitations

- **Different administrator account:** if the quick test's permission prompt is answered with
  another account's password, its backup and report go to that account's folders
  (`%LOCALAPPDATA%` and Documents), not yours.
- **Report after a quick test** opens with administrator rights (it is opened by the elevated app).
  Edge won't print PDFs as administrator, so the app prints them through a one-off scheduled task that
  runs as you; if that is blocked, the report is saved as HTML.
- **Two copies at once:** nothing stops you running two copies on the same card. Don't.
- **Capacity field** takes GB only (type `1000` for a 1 TB card).
- **Laptops:** the PC is kept awake, but closing the lid or running out of battery still stops the test.
  Plug in and leave the lid open.
- **PCs that block raw disk writes:** the quick test writes directly to the card's sectors. Some PCs
  refuse this ("Access is denied") even for administrators with the card locked, while ordinary file
  writes still work. The quick test then stops with an error instead of a verdict, and the card is left
  unchanged; use the full test. Company policies that block removable-drive writes affect both tests.
- **Very large or fast cards:** the full test is limited by the card's write speed; a 256 GB card
  can take many hours.
- The full test writes its data to a `FlashTester-testdata` folder on the card and removes it afterwards.
- Real-hardware testing so far: the full test on a fake card, a failed read-only card and a genuine
  16 GB card (passed). The quick test has been run on one real card, on a PC that blocked its raw writes,
  so its measuring and restoring have only been verified against simulated cards.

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

`engine_smoke` runs both tests against simulated cards (healthy, fake, wrap-around, unreadable spots,
write-protected, read-only, disconnected, cancelled, already holding files) and checks the quick test restores the original data.
`sample_reports` renders the report for each kind of result.

## Layout

- `flashtester/winio.py`: Windows API access (drives, unbuffered I/O, volume locking)
- `flashtester/engine.py`: full and quick tests
- `flashtester/report.py`: verdict logic and the HTML/PDF report
- `flashtester/app.py`: the window
- `tools/make_icon.py`: draws the app icon
