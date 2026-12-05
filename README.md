# Flash Memory Tester

A Windows desktop app that checks SD cards and USB drives for **fake capacity** and **faulty memory**,
then saves a two-page A4 PDF report written for non-technical readers.

## Requirements

| | Needed |
|---|---|
| Operating system | Windows 10 or 11, 64-bit. Python is not needed; it is built into the `.exe`. |
| PDF reports | Microsoft Edge (included with Windows 10 and 11). Without it, reports are saved as HTML. |
| Permissions | None. Both tests run as a normal user (run as administrator, Edge can't print the PDF and the report is saved as HTML). |
| Security software | The quick test writes to the card directly. Some security programs block that (for example Acronis Active Protection); allow `FlashMemoryTester.exe` in them, or use the full test. |
| Card connection | A card reader or USB port where the card shows up as a **removable drive with a drive letter**. |
| Card format | A readable file system (FAT32, exFAT or NTFS). Unformatted (RAW) or write-protected cards can't be tested. |
| Space on the PC | About 50 MB for the app and its temporary files. |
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
2. Pick the card, and optionally type what its label says (brand/model and capacity).
3. The **quick test** (under a minute to a few minutes) checks 256 spots spread over the whole card and puts
   the original data back. It reliably spots fake capacity, but can miss small faulty areas between spots.
   Files on the card are kept.
   The **full test** checks every byte (roughly 10 min for a fast 16 GB card, up to 2 h for a slow 32 GB
   card): it fills the free space with test data and reads it all back. Files on the card are kept, unless
   you tick *Delete all files on the card first* so the whole card is tested. Before deleting anything the
   app checks the card is still the one you confirmed.
4. Press **Start test**. The PC is kept awake, a live map shows good and bad areas, and the PDF report
   opens automatically at the end.

Reports are saved in `Documents\Flash Tester Reports` (raw results as JSON in its `Raw data` subfolder).
### How the quick test keeps your data safe

- It needs no administrator rights: Windows lets the signed-in user lock a removable card and read and
  write it directly through its drive letter.
- Before changing anything it writes one sector back with its own content. If Windows or security
  software refuses, the test stops with nothing changed.
- The original data at every spot is saved to `%LOCALAPPDATA%\FlashMemoryTester` (flushed to disk,
  with a checksum) before any test data is written, and put back afterwards, also after errors, a
  cancel or a disconnect. Each spot is read back to confirm it.
- If putting it back fails (card pulled out, writes refused), the saved data is kept and the app offers
  to restore it the next time it starts. It only restores onto the same card (same drive, size and
  first sector) and only if the saved data is unchanged; damaged or edited backups are never used.
- The card's first sector (boot sector) is never written.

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
- **Write-protected cards** (SD lock switch): refused up front with a clear message.
- **Unreadable cards**: reported as *Faulty*, not as fake or read-only.
- **Wrap-around fakes**: the full test catches any wrap size; the quick test also probes for them.
- **Card swapped after picking it**: drive details are re-read when you press Start and again after the
  confirmations, and before *Delete all files* the app checks it is still the same removable card.
- **Failed cards that ignore writes** (read-only without reporting it): the full test first writes a small
  file twice with different data; if both read back the same and neither is the test data, it stops within
  seconds.
- **Cards that already hold files**: the full test can only use free space, so the report shows where that
  starts and adds the space taken by files to the real-capacity estimate. If files fill most of the card, a
  fake whose real memory is already full can look like a read-only card; the report says so.

## Known limitations

- **Two copies at once:** nothing stops you running two copies on the same card. Don't.
- **Capacity field** takes GB only (type `1000` for a 1 TB card).
- **Laptops:** the PC is kept awake, but closing the lid or running out of battery still stops the test.
  Plug in and leave the lid open.
- **Managed PCs:** company policies that block writes to removable drives make the test fail.
- **Card identity:** card readers often report the same serial for every card, and some cameras format
  cards with a volume serial of 0000-0000, so a swapped card of the same size, format and label can't
  always be told apart. Don't swap cards while the app is asking for confirmation.
- **Very large or fast cards:** the full test is limited by the card's write speed; a 256 GB card
  can take many hours.
- The full test writes its data to a `FlashTester-testdata` folder on the card and removes it afterwards.
- Real-hardware testing so far: the full test on a fake card, a failed read-only card and a genuine
  16 GB card (passed); the quick test on the genuine 16 GB card holding files (passed in 32 s, the whole
  card was bit-for-bit identical afterwards).
- **Two programs on one card:** the quick test locks the card while it runs, so close other programs
  using it first.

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
write-protected, read-only, disconnected, cancelled, already holding files, writes refused by security
software) and checks the quick test restores the original data, keeps its backup when it can't, and
refuses damaged, edited or mismatched backups.
`sample_reports` renders the report for each kind of result.

## Layout

- `flashtester/winio.py`: Windows API access (drives, unbuffered I/O, volume locking)
- `flashtester/engine.py`: full and quick tests
- `flashtester/report.py`: verdict logic and the HTML/PDF report
- `flashtester/app.py`: the window
- `tools/make_icon.py`: draws the app icon
