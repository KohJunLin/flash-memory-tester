# Flash Memory Tester

Flash Memory Tester checks whether an SD card, microSD card or USB drive is **fake** or **faulty**.
It runs on Windows 11 and saves a two-page PDF report in plain English.

Cheap memory cards and USB drives bought online are often fake. A fake one claims to hold, say,
128 GB, but really holds much less. It seems to work until that real limit is reached. After that,
new photos and files look saved but are lost. This app finds out before you lose anything.

It can't tell you that a drive is genuine. Some counterfeits really hold what they claim but use slower
or lower-quality memory, and those can pass. See [What a pass doesn't tell you](#what-a-pass-doesnt-tell-you).

**Highlights**

- **Two tests:** a quick test that spots most fake-capacity drives in minutes, and a full test that checks every
  byte of free space and measures the drive's real capacity.
- **Keeps your files:** the quick test saves the parts of the drive it tests and puts them back
  afterwards. The full test uses only free space and doesn't change your files, unless you choose to
  delete them first. Copy them somewhere else before a full test anyway: on some fakes, new data
  overwrites them.
- **Tells fake from faulty:** a fake drive, a worn or failing one, and a drive that silently ignores
  writes each get their own verdict.
- **Plain-English PDF report** with the verdict, the drive's real usable size and what to do next.
- **Nothing to install:** a single program, with no administrator rights needed.
- **Handles problems safely:** if the drive is pulled out, the PC's drive is full, or security software
  blocks the test, the app says so and doesn't blame the drive.

<p align="center">
  <a href="https://github.com/KohJunLin/flash-memory-tester/releases/latest/download/FlashMemoryTester.exe"><img alt="Download for Windows" height="48" src="https://img.shields.io/badge/Download_for_Windows-2f855a?style=for-the-badge"></a>
</p>
<p align="center">
  Free for Windows · nothing to install · first time, see <a href="#2-open-it">Open it</a> if Windows shows a warning
</p>

<p align="center">
  <img src="assets/screenshot.png" width="720" alt="The Flash Memory Tester window during a full test of a fake 32 GB card. The map of the drive shows the first few sections working and the rest failing.">
</p>
<p align="center">
  <em>A full test of a fake 32 GB card under way: green sections store data, red ones lose it.</em>
</p>

Version 1.2.3.

---

## Part 1: For everyone

### What you need

- A Windows 11 PC. You do not need to install anything else.
- A USB port (and a card reader for SD and microSD cards) where your card or USB drive shows up in File
  Explorer with a drive letter, such as `E:` (shown in File Explorer next to its name).
- It must open in File Explorer. A brand-new card or USB drive does.
- About 340 MB of free space on the PC's main drive, usually C: (the quick test briefly keeps a copy of part of the drive).
  The full test needs no space on the PC.
- Microsoft Edge, which comes with Windows. The app uses it to make the PDF. If Edge is missing or
  can't make it, you get the report as a web page instead, which you can still save as a PDF.

You do **not** need administrator rights. Start the app normally: if it is started with "Run as
administrator", it asks you to start it normally instead.

### 1. Download the app

1. Go to the project's [Releases page](https://github.com/KohJunLin/flash-memory-tester/releases).
2. Under the newest version, click **FlashMemoryTester.exe** to download it. If you can't see it,
   click **Assets** first. You only need that one file; ignore the others (licence texts and source code).
3. Your browser may say the file "isn't commonly downloaded". Choose **Keep** (in Edge: the **…**
   menu next to the download, then **Keep**).
4. Keep it on your PC, for example on the Desktop. **Do not put it on the card or USB drive you want to test.**

There is nothing to install. The single file is the whole app.

### 2. Open it

1. Double-click **FlashMemoryTester.exe**.
2. The first time, Windows may show a blue box saying **"Windows protected your PC"**. This appears
   because the app is new and not signed by a known publisher. Click **More info**, then **Run anyway**.
3. Some antivirus programs also warn about it, for the same reason. See *My security software warns
   about the app* under *Problems and fixes* below.

### 3. Test a card or USB drive

The window has three numbered steps.

1. **Card or USB drive to test.** Insert it, then pick it from the list. If it is not there, press **Refresh**.
   It is the one that appeared when you plugged it in; the list shows its drive letter, name and
   size. Below the list the app shows its free space and how many files and folders are on it.
2. **What does its label or packaging say?** Optional. Type the brand and model (for example
   *SanDisk Ultra*) and the size printed on it in GB (for example `128`; for a 1 TB drive type
   `1000`). These go in the report.
3. **Type of test.** Pick the quick test or the full test (see the next section).

Then press **Start test** and answer **Yes** to the confirmation. Leave the drive in until the test
ends. The PC is kept awake while the test runs. A coloured map shows the drive's areas as they are
checked:

| Colour | Meaning |
|---|---|
| Grey | Not yet tested |
| Light blue | Written: test data written, not yet checked |
| Green | Works |
| Orange | Some data lost or wrong |
| Red | Fails |

When the test ends, the result appears at the bottom of the window and the report opens.
To stop early, press **Cancel** and answer **Yes**. You still get a report for the part already checked.

When you have finished, take the card or USB drive out safely: click it in File Explorer with the right
mouse button and choose **Eject**, then remove it.

### Which test should I use?

| | Quick test | Full test |
|---|---|---|
| Time | Usually 1–5 minutes (under a minute on a fast drive, 10–15 minutes on a very slow one) | Long: about 10 minutes for a fast 16 GB drive, up to 2 hours for a slow 32 GB drive, many hours for 256 GB. Stops early once a fake has lost enough data |
| What it checks | 256 spots spread over the drive | Every part of the free space |
| Finds fake capacity | Usually | Yes, when the drive is empty |
| Finds small faulty areas | Can miss them | Yes |
| Your files | Put back afterwards | Not changed by the app, unless you tick *Delete all files on the drive first*. **Copy them somewhere else first:** some fakes overwrite them |

**Start with the quick test.** It catches most fake-capacity drives in minutes. A few can pass it, because
they only start losing data once their small real memory is full. For a surer result, or if you plan to
store important photos on the drive, run the full test as well.

The full test only checks the drive's **free space**. To check the whole drive, copy your files off
first, then tick **Delete all files on the drive first, so the whole drive is tested**. The app asks
you twice before it deletes anything, and **Cancel** stops it, but what is already deleted is gone. Deleted files do not go to the Recycle Bin: they are gone.

### What the result means and what to do next

| Result | What it means | What to do |
|---|---|---|
| **Passed** | The drive stored data correctly everywhere it was tested. This doesn't prove it is genuine: see *What a pass doesn't tell you* below. | Use it normally, unless you have other reasons to doubt it. Keep backups of important files, as with any storage. After a quick test, run a full test for a surer result. |
| **Passed, but smaller than its label** | The drive works, but it is clearly smaller than the size you typed in. | Check the label again. If you typed the right size, ask the seller for a refund or a drive of the right size. |
| **Passed for the part tested** | The part Windows can reach works, but Windows can only reach part of the drive (less than 90%). A fake drive could still pass like this. | Back up the drive using the device it came from (camera, Raspberry Pi), since Windows can't read the hidden part. Then erase it with the free *SD Card Formatter* app from the SD Association so the whole card is usable, and test again. |
| **Passed, but possibly fake** | The spots checked work, but the drive reports a round size often seen on fakes, and some fakes pass a quick test. | Copy important files off. Then run a full test with *Delete all files on the drive first* ticked to find out. |
| **Not genuine (fake capacity)** | The drive holds much less than it claims. The report says roughly how much really works. | Stop using it for anything you want to keep. Ask the seller for a refund and report the listing. Keep the report, packaging and proof of purchase as evidence. |
| **Faulty** | Parts of the drive do not store data reliably, or the drive stopped accepting data. | Copy important files off and check they open. Stop using the drive. Ask for a warranty replacement. |
| **Faulty, possibly fake** | Parts of the drive do not store data reliably, and there are signs it may hold less than it claims: a suspicious size, a large share of the test data lost (even if a little of it survived), or almost everything failing from one point onwards. If Windows didn't start the test at the beginning of the drive, the report says the first part wasn't tested. | Copy important files off and check they open. Stop using the drive and ask for a refund. If you want to know for sure, run a full test once your files are safe. |
| **Faulty (not saving data)** | The drive no longer saves anything new. It has usually locked itself read-only because it is worn out or broken. | Copy your files off now, while they can still be read. The drive can't be repaired. Ask for a warranty replacement. |
| **Test incomplete** / **Stopped** | The test was cancelled, the drive was disconnected, something interrupted it, or writing or reading kept going wrong and then working when tried again. The report covers only what was checked. | Run the test again and let it finish. If the drive keeps disconnecting, try another USB port or reader. A drive that keeps dropping out can itself be faulty or fake. |
| **The test could not run** | Nothing was tested. A message box gives the reason. The report says "Nothing was tested" and gives next steps for that reason. | Follow the report's next steps, or see *Problems and fixes* below. |

> **If the app says "Some of the drive's original data could not be put back yet":** part of the
> drive's own data is still saved on your PC instead of on the drive. The report says so first,
> whatever the result. Don't use, delete files from or reformat the drive. Answer **Yes** when the
> app offers to put the data back. See *The app asks about a quick test that "was stopped…"* below.

The report has more detail: what was tested, a map of the drive, what the result means and the
recommended next steps.

<p align="center">
  <a href="assets/report-page1.webp"><img src="assets/report-page1.webp" width="400" alt="Page 1 of a report on a fake 32 GB card: the verdict Not genuine, the capacity figures, what was tested and a map of the drive showing where storage fails."></a>
  <a href="assets/report-page2.webp"><img src="assets/report-page2.webp" width="400" alt="Page 2 of the same report: what the result means, recommended next steps, technical details and how the test works."></a>
</p>
<p align="center">
  <em>The report from a full test of a fake 32 GB card. Click a page to see it full size.</em>
</p>

### What a pass doesn't tell you

A pass means the drive stored data correctly everywhere it was tested. It doesn't mean the drive is genuine.
Some counterfeits have their full capacity but cheat in other ways, such as:

- slower memory than the label promises
- used or low-quality memory that wears out sooner
- a well-known brand's name on a cheaper drive

The app doesn't try to detect these. Speed depends on the card reader, the USB port and the PC as much as on
the drive, and wear only shows after long use. So the speeds in the report are for information only.

If the price was far below the usual, the packaging looks wrong, or the drive is much slower than its label
says, ask the brand's customer support whether it is genuine, even if it passed.

### Where are my reports?

In your **Documents** folder, in **Flash Tester Reports**. Press **Open reports folder** in the app
to go there. Each report's file name has the date, the brand you typed (or *Drive*), the test type and
the result.
The **Raw data** folder next to them holds the same results in a technical format; you can ignore it.

### Is my data safe?

- **Quick test:** your files stay on the drive. Before it writes test data to a spot, the app saves
  what was there on your PC. Afterwards it puts it back and checks it. This also happens if you
  cancel or if there is an error. If the data can't be put back (for example the drive was pulled
  out), the app tells you straight away, keeps the saved copy, and offers to put it back, also the
  next time you open the app. Don't use or reformat the drive until that has been done.
- **Full test: copy your files to your PC first.** The app itself uses only free space, deletes only its
  own test folder, and doesn't change your files unless you tick *Delete all files on the drive first*.
  But on some fakes, filling the free space overwrites the files already there. The app can't prevent
  that or bring them back.
- **Quick test:** it is still best to copy anything important first. A fake or faulty drive can lose
  files on its own.
- **Files already missing?** Recover what you can before you test the drive.

### Problems and fixes

**My card or USB drive is not in the list.**
Press **Refresh**. Check it opens in File Explorer. If Windows says it must be formatted, the drive
has no readable format and can't be tested until you format it (this erases it). External hard
drives and SSDs are never listed. Some card readers, mostly built-in laptop ones, also make cards
look like fixed hard drives and are not listed either. Try a USB card reader.

**A folder called `FlashTester-testdata` is left on the drive.**
The full test normally deletes it at the end. If the drive was pulled out, or the PC or app crashed
or lost power, it stays behind. It only holds test data: delete it.

**"This drive is write-protected."**
Full-size SD cards have a small lock switch on the side. Slide it towards the metal contacts, take
the drive out, put it back and press **Refresh**.

**"This app is running from E: … so it can't test that drive."**
You opened the app from the drive being tested. Copy FlashMemoryTester.exe to your Desktop and run it from
there. The app also refuses a drive that holds its temporary files or reports.

**"The quick test needs about 336 MB free on this PC's drive C:…"**
The quick test keeps a copy of the parts of the drive it tests on the PC until it has put them back,
and the PC's drive is too full for that. Nothing on the drive was changed. Free up some space (empty
the Recycle Bin, or delete large downloads you no longer need) and run it again, or use the full
test, which needs no space on the PC. The amount is the same whatever the drive's size.

**My security software warns about the app, or blocks the quick test.**
The quick test writes straight to the drive's memory instead of saving normal files. Ransomware
(programs that lock up your files) does the same to disks, so antivirus and ransomware-protection
programs may pause or block the app, or show a warning such as "Possible ransomware detected". The app may
then say **"Windows did not let this app write to the drive directly…"** or **"Windows stopped letting
the app write to the drive part-way through the test…"**.
**The simplest fix is to use the full test instead.** It writes normal files, so security software
rarely stops it, and you don't need to change any settings. Most people should do this. Copy your files
off the drive first.

#### If you still want the quick test

1. Only go on if you downloaded the app from the official Releases page. If you are not sure where
   your copy came from, choose **Block** (or similar) in the warning, delete the file and download
   it again.
2. Move the app to a protected folder first. Security programs remember the trusted app by its
   location. In a protected folder, no other program can swap in a different file and take over that
   trust. This needs an administrator account on the PC; if you don't have one, use the full test.
   (The app still unpacks part of itself into a temporary folder each time it runs, so only keep the
   permission while you are testing.)
   - Open File Explorer and go to `C:\Program Files`.
   - Right-click an empty area, choose **New → Folder** and name it `Flash Memory Tester`. Windows
     asks for administrator permission: click **Continue** (or enter an administrator password).
   - **Copy** the app into the new folder; don't drag it (dragging moves the file but leaves it
     changeable by your account, which is what the protected folder is meant to prevent). Click
     **FlashMemoryTester.exe** in your Downloads folder or on the Desktop, press **Ctrl+C**, open the
     new folder and press **Ctrl+V**. Click **Continue** if asked.
   - Delete the copy in Downloads or on the Desktop, so you don't start the wrong one later.
   - Start the app from the new folder by double-clicking it, as usual (not as administrator).
   - Optional check: open PowerShell and run
     `icacls "C:\Program Files\Flash Memory Tester\FlashMemoryTester.exe"`. Only *Administrators*,
     *SYSTEM* and similar should have `(F)` or `(M)`; *Users* and your own name should show only `(RX)`.
3. Run the quick test. When your security program warns about **FlashMemoryTester.exe** in
   `C:\Program Files\Flash Memory Tester`, choose to allow or trust it. Then start the
   test again.
4. When you have finished testing, open your security program, find its list of allowed or trusted
   programs, and remove FlashMemoryTester.exe from it.

If security software blocks the app part-way through a quick test, the test stops without a result
and the app puts the drive's data back straight away. If that is blocked too, the data stays saved on
the PC, and putting it back needs the same access that was blocked (the full test can't help here):

1. Don't use or reformat the drive.
2. Allow the app as above.
3. Restart the app and answer **Yes** when it offers to put the data back.
4. Remove the permission again.

**"Windows did not let the app use its test files on the drive…"**
Something on the PC, usually security software, blocked the full test. Look in your security software for
a message about the app, or test the drive on another computer. It says nothing about the drive.

**"Another program kept one of the test files open…"**
The app waits about half a minute for this before it gives up. Close backup, photo and search programs,
or wait until a virus scan has finished, and run the test again.

**"The drive ran out of space after…"**
There was less room than the drive said. Run the test again and save nothing to the drive meanwhile. If it
happens again, copy your files off, format the drive in Windows (this erases it) and test it again.

**"The drive holds a file or folder with a name that Windows doesn't allow…"**
This can be damage, or a trick to make programs delete files on your PC, so the app doesn't delete anything
it isn't sure about. To empty the drive, format it in Windows (this erases everything on it).

**"Windows is set up not to allow writing to removable drives…"**
Some PCs, mostly work or school ones, have a policy that blocks writing to memory cards and USB
drives. Neither test can run there. Ask whoever manages the PC, or test the drive on another computer.

**"Another program is using the drive, so the quick test can't lock it."**
The quick test needs the drive to itself. Close File Explorer windows, photo programs, documents and
anything else using the drive, then try again. The app never forces the drive free, so nothing open
in other programs is lost.

**"The drive has no free space to test."**
The full test only uses free space. Use the quick test, which doesn't need any, or delete some files
from the drive, or tick *Delete all files on the drive first*.

**The app asks about a quick test that "was stopped before all of the drive's original data was put back".**
An earlier quick test did not finish putting the drive's data back. Insert that same drive and choose:
- **Yes** to put the original data back. The app first checks the drive still holds its test data, and
  then changes only those parts, so it won't overwrite a different drive or anything saved since.
- **No** to delete the saved data, only if you have reformatted the drive or don't need its files. The app
  asks once more before it deletes anything.
- **Cancel** if not now. The data is kept, and the app asks again next time.

If some of it can't be put back, or the drive now holds something else in those places, the saved data is kept. On a
faulty drive that may never change. Once your files are safe, choose **No** to delete the saved data.

Until this is done, the app won't start another test on that drive (or on that drive letter).

**The test stopped on my laptop.**
Plug the laptop in and keep the lid open. The app keeps the PC awake, but closing the lid or a flat
battery still stops it.

**The test is very slow.**
Speed depends on the drive and the reader. Older USB ports and readers are slower (USB 2.0 manages
about 35 MB/s). Use a USB 3 port (often blue) and reader if you have one.

**My report opened in the browser instead of as a PDF.**
This happens when Microsoft Edge couldn't make the PDF, for example because it is missing or security
software held it up. The report is the same. To get a PDF, follow the yellow note at the top of the
page: press **Ctrl+P**, choose **Save as PDF** or **Microsoft Print to PDF** as the printer, set the
paper size to **A4** and save. The note itself isn't printed.
If it keeps happening, the file `edge-print.log` in `%LOCALAPPDATA%\FlashMemoryTester` (paste that into
File Explorer's address bar) records why Edge didn't make the PDF.

### Good to know

- Test one drive at a time. Only one copy of the app can be open at once.
- Don't swap cards or USB drives while the app is asking you to confirm. Card readers often report every card the
  same way, so the app can't always tell two similar cards apart.
- The app is made for SD/microSD cards and USB drives, not hard drives or SSDs. It never lists your
  PC's main drive.

---

## Part 2: Technical details

### Requirements in detail

| | Needed |
|---|---|
| Operating system | Windows 11, 64-bit. Python is not needed; it is built into the `.exe`. |
| PDF reports | Microsoft Edge from Program Files (run headless with its sandbox on, a temporary profile, and a 90 s limit after which Edge and its helper processes are ended). On some PCs `msedge.exe` hands the job to another Edge process and exits at once, so after it exits the app waits up to 20 s for a complete PDF (checked by its start and end markers) before deciding the try failed. Printing is tried up to three times (after 3 s, then 10 s). Each try's outcome and Edge's own messages go to `%LOCALAPPDATA%\FlashMemoryTester\edge-print.log` (kept small). If all fail, the report is saved as HTML with an on-screen note on how to print it to PDF (hidden when printing). The report page carries a Content-Security-Policy that blocks scripts and loading anything. |
| Permissions | None. Both tests run as the signed-in user, and the app refuses to run as administrator. |
| Security software | The quick test opens the volume directly (`\\.\X:`) and writes to it. Behaviour-based protection (ransomware protection, some antivirus) may block that. Prefer the full test; if the quick test is needed, allow the exe only from an administrator-only folder, and only while testing. Note that the one-file exe unpacks its Python runtime to `%TEMP%` on every run, so an exclusion by path protects the launcher but not those files; a signed or installed (one-folder) build would be better for anyone who trusts it permanently. |
| Drive connection | A device Windows reports as **removable** (`DRIVE_REMOVABLE`) with a drive letter. |
| Drive format | A readable file system (FAT32, exFAT or NTFS). Unformatted (RAW) or write-protected drives can't be tested. |
| Space on the PC | About 50 MB for the app and its temporary files, plus up to 256 MB of the drive's data while a quick test runs. |
| Memory and CPU | Any PC that runs Windows 11. The app uses under 100 MB of RAM, and up to about 400 MB while a quick test puts data back. |

Notes:
- External hard drives and SSDs are out of scope: Windows reports them as *fixed* disks, so the app
  doesn't list them (and the system drive can never be picked by mistake). Some card readers also
  report as fixed and won't show up.
- The app won't test the drive it runs from, its PyInstaller unpack folder, `%TEMP%`, `Documents`
  or `%LOCALAPPDATA%`.
- The `.exe` isn't code-signed, so SmartScreen may warn on first run. Some antivirus programs also
  flag self-extracting Python (PyInstaller) apps; building it yourself with `build.ps1` gives the same
  program (not a byte-identical file). Each release lists the exe's SHA-256 checksum.

### Files the app creates

| What | Where |
|---|---|
| Reports (PDF, or HTML) | `Documents\Flash Tester Reports` |
| Raw results (JSON; the drive's label, file names and serial numbers are left out. They name the app version that ran the test, and a full test lists every check made while filling) | `Documents\Flash Tester Reports\Raw data` |
| Quick test backups (only while a test runs, or after a failed restore) | `%LOCALAPPDATA%\FlashMemoryTester` (usually `C:\Users\<you>\AppData\Local\FlashMemoryTester`) |
| Full test data on the drive (removed at the end) | `FlashTester-testdata` folder in the drive's root |

### How it works

Every block of test data is stamped with a unique run ID and its own position. Data is read back
bypassing the Windows cache. A block that does not match was either **never stored** (no valid stamp:
the usual fake-drive behaviour) or **overwritten by data meant for another position**. The second case
is *wrap-around*: a fake drive that ignores the high address bits, so writes past its real capacity
land back at the start and overwrite earlier data. The distance between the two positions gives the
real capacity.

**Full test** (writes and checks all free space, the same general approach as other tools for checking cards and USB drives):
- First writes a small file twice with different data. If both read back the same and neither is the
  test data, the drive is ignoring writes and the test stops within seconds.
- Then fills the free space (minus a small safety margin of 4–64 MB) with files of stamped 4 KB
  blocks in `FlashTester-testdata`, and reads them all back.
- While filling, it re-reads up to 128 samples of 1 MB, spread over everything written so far: after the
  first 1 GB, then each time 25% more has been written (10% once something is missing). If at least a
  quarter of the samples, standing for at least 1 GB, are gone on two reads, the drive is losing data. It
  then keeps writing until at least 4 GiB has been written past the first lost sample (or the free space is
  full, if that comes first), and stops. The extra writing matters: a few pieces that survive, such as the
  newest data a fake keeps in a small buffer, are a large share of a short run of lost data and a small share
  of a long one. If most of the lost samples couldn't be read at all (rather than reading back wrong), it stops
  at once, because that is a fault and more data won't change it. It then reads back everything it wrote, so
  the verdict rests on a full check of that part, not on the samples. A fake with 4 GB of real memory is
  usually caught after about 8 GB written, whatever size it claims.
- If the lost samples had read back correctly earlier and the oldest went first, the drive is dropping old
  data to make room for new: also a fake, even though its first part doesn't work.
- Stopping early can only show that a drive is bad. A genuine drive is always filled completely.
- Windows carries on writing where it last stopped, even after those files are deleted. After an earlier
  test that can be past a fake's real memory, where nothing is kept. So the test first locks and dismounts
  the drive for a moment, which makes Windows start from the beginning again. It then looks up where its
  first file really went. If that isn't the start of the free space (for example because another program
  was using the drive, or the drive's file system is damaged: a real fake's was, and Windows put every new file
  10 GiB in; on a clean format it can also begin at the next GiB mark after existing files), the part of the drive before it isn't tested, the report says so, and the test doesn't conclude
  that the drive ignores writes. The samples are checked and the test stops early all the same, wherever the
  data lies: a drive that keeps everything loses nothing, so it still passes. If nothing at all was kept from
  the first byte, only an upper limit is known: the drive keeps nothing from that point, but nothing is known
  about the part before it. That is *Faulty, possibly fake*, never *Not genuine*, and the report advises
  unplugging the drive, plugging it in again and testing again.
- Catches wrap-around of any size.
- A handful of misplaced blocks among much lost data is not wrap-around: the misplaced blocks must make up at least half of
  what was lost, and then no real size is stated from them. The report says earlier data "was overwritten" on the same
  condition. After an early stop, a loss in the last few percent of what the plan had still to write is still treated as
  a fault, not as a fake.
- The app doesn't change existing files, unless *Delete all files on the drive first* is ticked. A wrap-around
  fake, or one that keeps only the newest data, can still destroy them while the free space is filled, so the
  confirmation says to copy them first.
- A piece that reads back wrong, or not at all, is read again. If the second read is right, it counts as good and the
  report mentions it. (Once 64 pieces have failed twice, the rest are read once.) An error when writing, or when creating
  or opening a test file, must show three times, at every spot, however many have failed already. Putting the saved data back tries just as often. With four or more problems that went away and no lasting one, there is
  no clear result.
- A drive that takes data and then says it is write-protected is *Faulty*: failing drives lock themselves. What was
  written is still checked.
- *Delete all files* checks several times a second that it is still the same drive, and stops if it isn't or if you cancel
  (also while it is still checking the file names).
- After a lasting write error the test stops filling. What was written is then read back as usual.
- "Access denied" and "in use" are never counted against the drive. If a test file is in use, the test waits up
  to 30 s. If it is still blocked, or the drive runs out of space before the planned amount, what was written is
  still checked where possible. The result is *Test incomplete*, unless bad data was found.
- Test files are never compressed, also on an NTFS drive set to compress everything.

**Quick test** (samples spots across the drive, the same general approach as other tools for checking cards and USB drives):
- Opens the volume through its drive letter and locks it. If other programs have files open on it,
  the lock fails and the test stops; it never forces a dismount. It tests up to 256 spots of 1 MB
  each, spread evenly from near the start to the very end of the volume.
- Writes all spots first, then reads them all back, so wrap-around shows up. It then probes for
  wrap-around directly: data written high up that appears lower down. The distance found can be several times
  the real capacity, so it also looks for every smaller size that fits, down to 64 MiB. One misplaced block
  isn't enough: the data of most of the highest spots must show up at that distance. Otherwise it is a fault.
- Wrong reads and errors are tried again as in the full test, also while the original data is being saved.
- A spot that reads differently each time is never written to. It counts as failed, but not as an error the drive reported.
- A drive that makes itself write-protected part-way, also while its data is being put back, is *Faulty*.
- Compares each failed spot with its saved original data to detect drives that ignore writes.
- After locking, it checks the locked device has the same size and serial as the drive confirmed.
- If Windows refuses a write with "access denied" (security software), the test stops without a
  verdict instead of counting the refused spots as failed. If a removable-storage policy (Group Policy
  `RemovableStorageDevices` or `StorageDevicePolicies\WriteProtect`) is the cause, the app says so
  instead. A drive that refuses every test write with an I/O error is judged (it isn't saving data).

**Verdicts:**

| Verdict | Rule |
|---|---|
| Passed | Everything read back exactly as written |
| Passed, but smaller than its label | As *Passed*, but the drive reports less than 85% of the size typed in |
| Passed for the part tested | No errors, but the partition (in the full test also its file system) covers less than 90% of the device, so the rest wasn't tested |
| Not genuine (fake capacity) | Storage works up to a point, then (almost) everything above it fails, or the drive wraps around and overwrites its own start, or (full test) it drops its oldest data as more is written. In both tests the failing part must start below 97% of what was tested (the full test also needs at least 1% to fail): failures only in the last few percent are a fault, not fake capacity, and the report says so. The failing part must also be at least 3% of the whole drive (after an early stop, of what the plan still had to write after the first loss, when the loss was silent). Wrap-around counts in the full test only if at least 1% of what was tested was lost, at least half of the silently lost data (not counting what couldn't be read) was replaced by data from elsewhere, and no more data survived than the real capacity it points to (plus 2%, and plus the size of existing files if at least a quarter of the test data was lost). If the drive reported errors for more than half of what failed, it is *Faulty, possibly fake* instead, because fakes usually lose data silently |
| Faulty | Errors that don't fit the fake pattern above, areas that can't be read, or a drive that stopped accepting data |
| Passed, but possibly fake / Faulty, possibly fake | A quick test that passed or found faults, on a drive whose size is a multiple of 1,000 MiB or 1 GiB and 0–10% above a size drives are sold as (for example 32,000 MiB as "32 GB"). Also a faulty drive, in either test, that silently lost at least 25% of the data checked (quick test: spots with a reported error or unsteady data don't count as silent), that failed like a fake but mostly with reported errors, or (full test) that failed like a fake in less than 3% of the drive when less than 25% of it could be tested. Also a full test that lost at least 50% but under 90% of what was written after the first loss (the report says how much survived), and one whose data Windows didn't place at the start and lost everything from the first byte on (the report gives only an upper limit) |
| Faulty (not saving data) | Nothing written was kept, not even at the start (in the full test, only if Windows put the test data at the start of the free space): the drive has failed, usually by silently locking itself read-only. A quick test where the drive reported a write error for every write that was tried says so (the writes were refused) instead of describing silent loss |
| Test incomplete | Cancelled or drive disconnected (also before anything was checked), an error after testing began, or a full test that could not fill all the free space for a reason that isn't the drive's fault; the report covers only what was actually checked |
| Test could not run | An error stopped the test before anything was checked. A run that didn't finish, wasn't cancelled and didn't lose the drive always counts as an error, even if the error had no message |

With any other verdict, the report also points out a drive that reports less than 85% of the capacity typed in.

**The report** is two A4 pages: verdict, headline numbers, what was tested, a map of the drive, what
was found, what it means, next steps, technical details and the method. When a test couldn't run, it
says "Nothing was tested", leaves out the map (tiles show "—"), describes the method as how the test
normally works, and gives next steps by cause: security software (`blocked`, or `blocked_full` in the full
test), the drive or a test file in use (`in_use`, `files_in_use`), space taken by something else
(`space_taken`), a removable-storage policy (`policy`), or anything else. Whenever original data from the drive is
still saved on the PC, the verdict box and the first next step say so, whatever the verdict. Error
messages are shown in plain words, without Python's labels such as `[Errno 5]`, and text from the
drive (labels, file names) and the brand typed in have control and invisible formatting characters
removed. Errors from deleting files on the drive don't include the file's name.

### How the quick test keeps your data safe

- It needs no administrator rights: Windows lets the signed-in user lock a removable volume and read
  and write it directly through its drive letter.
- Before opening the drive it checks the PC's drive has room for the saved data (about 340 MB). If the
  drive fills up anyway while the data is being saved, the test stops before anything is written to
  the drive and the partly saved copy is deleted.
- While saving, every spot is read twice, the second time only after all spots have been read once, and a third
  time if the two differ (after reading another spot, so it doesn't come from the reader's memory). Content counts
  only if it came back the same twice. A spot with blocks that read differently each time is treated like one that
  can't be read: it is never written to. Only one that is pure noise, with nothing in common between reads in at
  least 98% of its blocks, is taken for a fake's missing memory, and is tested.
- The original data at every spot is saved to `%LOCALAPPDATA%\FlashMemoryTester` before any test data
  is written: the data file is flushed to disk, then opened so no other program can change it until
  the test has finished, and its details file (positions, drive details, SHA-256 checksum) is written
  to a temporary file, flushed, and renamed with write-through. Only then is the drive written to.
  Before putting the data back, its checksum is checked again.
- After saving, the test first writes one 4 KB block back with its own content. If Windows or security software
  refuses, the test stops with nothing changed.
- Before putting data back, it checks that the drive still holds the test's data or its original data. If it holds
  neither, it may be another card: nothing is written and the saved data is kept.
- The original data is put back afterwards, also after errors, a cancel or a disconnect, highest
  spots first (so wrap-around overwrites are fixed last), and each spot is read back to confirm it.
  A spot that doesn't read back correctly is written again up to twice. If any spot still doesn't hold its original
  data, the saved data is kept, except for a fake's missing memory, which never held any. A spot that passed the
  test but doesn't take its data back is marked as failed in the result.
- If putting it back fails, the window says so at once and offers to restore it (in the background),
  and the app offers again every time it starts. New tests on that drive (matched by drive letter, or
  by size and either serial) are blocked until then. Deleting the saved data needs a second confirmation.
- Restoring a saved copy later is checked against the drive itself, not just against the saved file:
  - The saved file must be unchanged (SHA-256), is opened so no other program can change it while
    in use, and its spots must be exactly the ones the quick test uses for a drive of that size.
  - The drive is looked for at its old drive letter, or, if exactly one other removable drive has
    the same device serial and size, there (a drive with no device serial only at its old letter).
    After locking, the device serial is checked again. The drive must be removable, not one the app or Windows
    uses, and have the same size. If the drive's file system can still be read, its device serial and
    volume serial must match too.
  - Every spot is read first. A 4 KB block counts as the test's only if it is exactly what the test
    wrote: the block meant for that place (or some of its 512-byte pieces, as after a power cut or
    if Windows has changed the rest since), or a complete block meant for another spot (stored there by a wrap-around
    fake). Look-alike data with the right header but other content does not count.
  - If no readable spot holds the test's data and some hold other data, nothing is written at all,
    even if some spots can't be read: it is a different drive, or this one was reformatted or used
    since. Spots that already read as random noise when they were saved (a fake drive's missing
    memory) don't make the app think it's a different drive.
  - Otherwise only the test's blocks are rewritten; blocks holding anything else (files saved since,
    noise) are kept as they are. Each spot is read again just before it is written. A spot that can't be read
    as a whole is read 4 KB at a time, and only the test's blocks and those that can't be read are given
    their saved content. As that can be slow, at most 8 such spots are done each time.
  - A spot that the drive corrupted when its data was put back is tried again, but only if it still holds exactly what it
    was left with. The app notes that (as a SHA-256) with the saved data. Anything else there could be new files.
  - When all spots are done, they are all read once more, because a drive can repeat from memory what it didn't store.
  - The saved data is deleted only once every spot holds its original data again (apart from a fake's missing
    memory). Otherwise it is kept, and only you can delete it.
- Old-format or damaged saved copies are never written to a drive; the app only offers to delete them.

### What the app handles

- **Drive pulled out or reader stops responding** mid-test: reported as *Test incomplete*, never as fake.
- **Write-protected drives** (such as the SD lock switch): refused up front with a clear message.
- **Unreadable drives**: reported as *Faulty*, not as fake or read-only.
- **Wrap-around fakes**: the full test catches any wrap size; the quick test also probes for them.
- **Drive swapped after picking it**: drive details are re-read when you press Start and again after
  the confirmations, and before *Delete all files* the app checks it is still the same removable drive.
  If it isn't, the full test leaves the other drive completely alone (including any test folder of its
  own).
- **Failed drives that ignore writes** (read-only without reporting it): detected by both tests.
- **Drives that already hold files**: the full test can only use free space, so the report's map shows
  the files as a separate block. On a fake, the real capacity is taken from where the first lost data was
  on the drive. If Windows can't tell, the space taken by files is added to the test data that was kept.
  The report also says if part of the files appears to be beyond the real memory. If files fill most of
  the drive, a fake whose real memory is already full can look like a read-only drive; the report says so.
- **Links and unsafe names on the drive**: the full test never follows links (junctions or symbolic links) on
  the drive, and never uses a file name that Windows doesn't allow, so a prepared drive can't make it write to
  or delete from the PC. *Delete all files* checks every name first and deletes nothing if one is unsafe.
- **Partly covered devices**: if the drive letter covers less than 90% of the device (other partitions
  or unformatted space), the app warns before the test and the report says the rest was not tested.

### Known limitations

- **A drive that refuses every write is slow to test:** each failed write is tried three times, so the quick test of
  such a drive takes about three times as long as before (roughly half an hour if each failed write takes a second;
  much longer if the drive takes tens of seconds to answer). It can be cancelled between spots.
- **A genuine drive with one big silent dead area:** if a large drive has one area wider than 4 GiB that silently loses
  data, the full test stops early and calls it *Not genuine*, because it stops before it can see the good part beyond.
  This should be very rare. If you doubt such a result, run the test again after unplugging and re-plugging the drive.
- **Counterfeits with their full capacity** (slow, worn or relabelled memory) are out of scope. The app doesn't
  control the reader, port or PC, so its speed measurements can't be used as evidence, and endurance can't be
  measured without wearing the drive out. The report says that a pass doesn't prove a drive is genuine.
- **Files during a full test:** the app can't protect files already on a wrap-around fake, on one that keeps only
  the newest data, or on a drive whose record of free space is damaged. Copy them first.
- **Files during a quick test:** a faulty drive, or a fake that keeps only the newest data, can lose files even though the app
  puts back what it wrote over. Copy files you can't replace first.
- **Using a drive before its data is put back:** if the drive was used after an interrupted quick test, files
  saved or changed since can end up damaged.
- **Fakes that repeat their last read:** the quick test can say that a spot's original data was not put back when it
  was. The saved copy is kept, so nothing is lost, but the verdict can be worse than the drive deserves.
- **Other programs:** the quick test needs the drive to itself; close other programs using the drive
  first.
- **Capacity field** takes GB only (type `1000` for a 1 TB drive).
- **Laptops:** the PC is kept awake, but closing the lid or running out of battery still stops the test.
- **Managed PCs:** company policies that block writes to removable drives stop both tests; the app
  says so.
- **Drive identity:** card readers often report the same serial for every card, and some cameras format
  cards with a volume serial of 0000-0000, so a swapped card of the same size, format and label can't
  always be told apart.
- **Very large or fast drives:** the full test is limited by the drive's write speed; a 256 GB drive can
  take many hours. Only a drive that loses a lot of data finishes sooner.
- **Quick test scope:** it samples the volume, so it can miss small faulty areas between spots, and it
  only covers the partition behind the drive letter. It writes at most 256 MB, so a fake that hands out
  its real memory as it is written to, or keeps only the newest data, can pass most or all spots. The
  report warns when the drive's size is suspicious, but such a fake with an ordinary size can still pass. No quick test
  can rule these out: it would have to write more than the drive really holds. The full test does.
- **Real-hardware testing so far:** the full test on a fake card, a failed read-only card and a genuine
  16 GB card (passed); the quick test on the genuine 16 GB card holding files (passed in about
  30 s, run both from Python and from the built exe; the whole card was bit-for-bit identical
  afterwards). With 1.2.0, a fake 32 GB card with 4.25 GB of real memory: the full test stopped early and
  gave the right capacity in about 15 minutes instead of 75, also run straight after another test, with
  files on the card (all intact afterwards) and from the built exe; the quick test took about 90 s.
  With 1.2.1, the built exe passed the genuine 16 GB card in both tests: the full test filled it completely in
  7 minutes, and the card was bit-for-bit identical after the quick test. With 1.2.2, the
  built exe gave the same results on that card. It also caught the fake 32 GB card again: the quick test took 2.5 minutes and
  left the first 4.2 GB, which really stores data, as it was; the full test stopped early and gave the
  right capacity in 16.5 minutes. With 1.2.3, the built exe ran two full tests on a fake "2 TB" stick (about 3.42 GB of real memory) with test files on it; both said "Not genuine", 3.42 GB, and the files were identical afterwards. A 1.2.3 full test on a genuine, empty 16 GB card passed in about 6 minutes (15.85 GB written and checked, no errors, about 80 MB/s each way). A 1.2.3 quick test on a genuine 31.46 GB stick passed with no errors, but the stick was very slow (about 0.6 MB/s) and already held files that wouldn't open, so it shows nothing about whether files survive. How it handles errors, retries and drives that fail part-way has been
  checked in simulation only. Fakes
  that keep only the newest data have been checked in simulation only. The "could not run" report was produced for real when security software blocked the
  quick test; the HTML fallback and the other error cases have been checked in simulation only.

### Command-line options

`FlashMemoryTester.exe [--drive E] [--quick | --full] [--brand "SanDisk Ultra"] [--capacity 128] [--autostart]`

`--autostart` starts the test (after the usual confirmations) only if the drive given with `--drive`
is present. The quick test is selected unless `--full` is given.

### Building

```powershell
powershell -ExecutionPolicy Bypass -File .\build.ps1
```

It needs Python on `PATH`. It creates a fresh `.venv` each time, installs the exact build tools listed
in `tools\build-requirements.txt` (checked against their SHA-256 hashes, wheels only), and writes
`dist\FlashMemoryTester.exe`, plus `dist\LICENSE` and `dist\THIRD-PARTY-NOTICES.txt`, which are
published with every release. The unused `ssl` and `decimal` modules are left out of the exe.

### Development checks

Run `build.ps1` first (it creates `.venv`), or use any Python 3 (developed with Python 3.15):

```powershell
.\.venv\Scripts\python.exe -m tests.engine_smoke "$env:TEMP\fmt-engine"
.\.venv\Scripts\python.exe -m tests.sample_reports "$env:TEMP\fmt-samples"
```

`engine_smoke` runs both tests against simulated drives (healthy, fake, wrap-around, keeping only the newest data, unreadable spots, fakes found part-way through a full test,
write-protected, read-only, disconnected, cancelled, killed mid-test, already holding files, writes
refused by security software at the start or part-way or by a removable-storage policy, test files in use,
running out of space, reads that differ each time, cancelling or swapping while deleting, links and unsafe names on the
drive pointing at the PC, a drive swapped just before locking, errors with no message) and
checks the quick test restores the original data, keeps its backup when it can't, and never writes a
damaged, edited, old-format or mismatched backup to a drive, or over data saved since.
`sample_reports` renders the report for each kind of result.

### Layout

- `FlashMemoryTester.pyw`: the entry point that `build.ps1` packages
- `flashtester/winio.py`: Windows API access (drives, unbuffered I/O, volume locking)
- `flashtester/engine.py`: full and quick tests
- `flashtester/report.py`: verdict logic and the HTML/PDF report
- `flashtester/app.py`: the window
- `tools/make_icon.py`: draws the app icon
- `tools/notices-header.txt`: the start of `THIRD-PARTY-NOTICES.txt`
- `tools/build-requirements.txt`: the build tools, pinned by hash
- `assets/`: the icon and the README's images
- `tests/`: the simulated-drive tests and sample reports
- `docs/SPEC.md`: the rules the app must follow, and why; read it before changing the app
- `CLAUDE.md`: working instructions for AI coding agents
- `LICENSE`: the MIT licence

## Licence

Flash Memory Tester is free software under the [MIT License](LICENSE): you may use, copy, change
and share it, as long as the copyright and licence notice stay with it. It comes with no warranty.

The `.exe` also contains Python, Tcl/Tk, OpenSSL (libcrypto), a few small libraries and the
PyInstaller bootloader (GPL with an exception that allows this use), each under its own licence;
`THIRD-PARTY-NOTICES.txt` (published with every release) lists them with their licence texts.
