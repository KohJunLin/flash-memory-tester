# Flash Memory Tester: specification

This says what the app must do, what it must never do, and why. It is for anyone changing the app,
including AI coding agents. Read it before changing anything in `flashtester/`.

- The [README](../README.md) tells users how to use the app, and its Part 2 describes each mechanism in detail.
- The code holds the exact numbers. Where this file gives one, it names the constant or function.
- This file holds the rules and the reasons. Each rule has an ID (such as S3) to use in commits and reviews.

If a change breaks a rule here, either the change is wrong or the rule needs changing. Changing a rule is the
maintainer's decision. Update this file in the same commit.

## 1. Purpose and scope

The app answers one question for a non-technical person: **does this SD card or USB drive really hold what it
says, and does it store data correctly?** It doesn't answer "is it genuine?": see V9. It answers with a plain verdict and a two-page report that can be shown to a seller.

| In scope | Out of scope |
|---|---|
| Removable drives with a drive letter and a readable file system | Hard drives and SSDs that Windows reports as fixed disks |
| Fake capacity, faults, drives that silently stopped saving | Repairing or reformatting drives, or restoring their real size |
| Showing speeds, for information only | Detecting counterfeits that have their full capacity but are slow, worn, low-quality or relabelled |
| Windows 11, as a single exe that needs no installation | Other systems; installers; administrator rights |
| Working offline | Accounts, telemetry, update checks, any network use |
| Putting back data the quick test itself moved | Recovering files that were already lost |

Priorities, in order, when they conflict:

1. Never lose or damage the user's data.
2. Never give a wrong verdict. "No clear result" is better than a wrong one.
3. Be understandable to someone with no technical knowledge.
4. Be fast.

## 2. Safety rules

These must always hold. A change that weakens one needs the maintainer's explicit agreement.

**Choosing the drive**

- **S1. Removable drives only.** Never the system drive, or one the app or Windows is using: the exe's own drive,
  its unpack folder, `%TEMP%`, Documents or `%LOCALAPPDATA%` (`is_testable_removable`, `app_drive_letters`).
- **S2. Check it is still the same drive** after every point where it could have been swapped: on Start, after the
  confirmations, when the test begins, (quick test) after locking and before putting data back, and (full test) all
  through *Delete all files*, after it, and before removing the test files. If it isn't, change nothing on it, including
  any test folder.
- **S3. Never force a lock or dismount.** Another program may have unsaved work on the drive.

**Full test**

- **S4. The app never changes existing files** unless the user ticks *Delete all files on the drive first*. If the drive
  holds files, or they can't be listed, a second confirmation is required whose default is No. Cancel must stop the
  deletion at once. This doesn't make them safe: on a wrap-around fake, or one that keeps
  only the newest data, filling the free space destroys them inside the drive, and nothing can prevent it. So the
  confirmation must say to copy them first, and nothing may promise that they survive a full test.
- **S5. Never leave the drive.** Don't follow links on it (junctions, symbolic links), and don't use a file name from it
  that Windows doesn't allow (`_child`). A prepared drive could otherwise make the app write to or delete from the PC.
  Before deleting all files, check every name first, and delete nothing if one is unsafe.
- **S6. Apart from S4's option, `FlashTester-testdata` is the only thing the test removes**, and only on the confirmed
  drive. That includes one left by an interrupted test.

**Quick test**

- **S7. Save before writing.** The original data of every spot, its checksum and its details file must be safely on the
  PC's disk before any test data is written to the drive. If the PC lacks the space, stop with nothing changed.
  Saved data must have read the same at least twice (`_confirm`). Even the write check (D13) comes after saving, and
  its spot is restored and checked like the others.
- **S8. Always put the data back**, also after an error, a cancel or a disconnect. Go from the highest spot to the
  lowest, so that on a wrap-around fake the real data is written last. Read each spot back. When all are done, read
  them all once more before deleting the saved data (D21).
- **S9. Keep the saved data unless every spot holds its original data again**, also if a spot failed the test or holds
  something else now. The only exception is a fake's missing memory, which never held any (S11). If some is left, say so first in the window and
  the report, whatever the verdict. Offer to restore it at every start, and block new tests on that drive until then.
  Only the user may delete it before that, after a second question whose default is No.
- **S10. A later restore trusts the drive, not the saved file.** Write only over blocks that are exactly what this test
  wrote (decided for each 512-byte piece), and read them again just before writing. Never write a damaged, edited, old-format or mismatched copy. There are two
  exceptions. 4 KB blocks that can't be read get their saved content back, and only if nothing else shows it is a
  different drive. A spot that the drive corrupted is written again if it still holds exactly what it was left
  with (`left` in the details file, D25).
- **S11. Never write to a spot whose content isn't known**: one that couldn't be read when saving, or that read
  differently each time. A spot that is pure noise, with nothing in common from one read to the next in at least 98% of
  its blocks, is a fake's missing memory, and may be tested.

**App and report**

- **S12. Never run as administrator.** Nothing needs it.
- **S13. Never suggest a lasting security exception.** Recommend the full test first. If an exception is still wanted: only
  for the official download, from a folder only administrators can change, and removed afterwards. Keep this advice
  general, not about one product.
- **S14. Text from the drive or typed by the user is untrusted.** Clean it (`clean_text`) and escape it (`esc`) in the
  report. The report allows no scripts and loads nothing.
- **S15. Keep private details out of saved results**: no file names or label from the drive, and no device or volume
  serial.
- **S16. Never overwrite an existing report.**

## 3. Kinds of bad drive, and what each test can see

| Kind | What it does | Quick test | Full test |
|---|---|---|---|
| Discarding fake | Keeps data up to its real capacity; the rest is lost | Yes | Yes |
| Wrap-around fake | Writes past the real capacity land on earlier data | Usually | Yes |
| Fake that fills as it is written to | Any address works until the small real memory is full | **No**: only warns if the size is suspicious | Yes |
| Fake that keeps only the newest data | Drops the oldest data to make room | **No**: only warns if the size is suspicious | Yes. "Not genuine" if the loss is seen happening, otherwise "possibly fake" |
| Counterfeit with its full capacity | Stores everything, but is slow, wears out early or carries a false brand | **Out of scope**: passes | **Out of scope**: passes |
| Failed, silently read-only | Accepts writes, keeps none | Yes | Yes |
| Worn or faulty | Errors here and there | Only at the spots sampled | Yes, in the free space |

**Counterfeits with their full capacity are out of scope on purpose.** The app doesn't control the card reader, USB port
or PC, so a slow result says little about the drive. Endurance can't be measured without wearing the drive out. Don't add
speed ratings, speed-based warnings or endurance estimates: they would accuse genuine drives and clear bad ones.

**No quick test can rule out the two kinds marked "No".** It would have to write more than the drive really holds.
Don't claim otherwise anywhere, and don't try to fix it with more spots.

The full test sees only free space. If files already fill a fake's real memory, it looks like a read-only drive, so the
report must say that it could be a fake (`could_be_full_fake`).

## 4. Verdicts

`report.analyse()` decides the verdict from the raw result; `engine.py` only measures. The exact thresholds are in the
README's verdict table and in that function.

| Verdict | Needs |
|---|---|
| Passed | The test finished and everything checked read back exactly |
| Passed, but smaller than its label | As above, but the drive reports less than 85% of the size typed in |
| Passed for the part tested | As for *Passed*, but the drive letter (in the full test also its file system) covers less than 90% of the device |
| Passed, but possibly fake | Quick test passed, but the size is suspicious (`suspicious_size`) |
| Not genuine (fake capacity) | Evidence of *missing* memory: a working part then (almost) all silently lost, wrap-around, or old data seen disappearing |
| Faulty | Errors that don't fit a fake, or the drive stopped accepting data (`write_stop`) |
| Faulty, possibly fake | Faulty, and one of: a suspicious size (quick test), at least 25% silently lost (spots with a reported error or unsteady data don't count, V4/V11), the pattern of a fake but mostly with reported errors (`errors_from`), or that pattern in the little free space of a nearly full drive (`few_tested`) |
| Faulty (not saving data) | Nothing written was kept, not even at the start of the free space (`at_start`). If the quick test's drive reported a write error for every write that was tried (`writes_refused`), the report says it refused the writes and doesn't call the loss silent (V4, V8) |
| Test incomplete | Cancelled, disconnected or failed part-way; covers only what was checked |
| Test could not run | Stopped before anything was checked |

- **V1. "Not genuine" is an accusation** that people take to sellers. Use it only with evidence of missing memory.
  A suspicious size, the brand or the speed is never enough. Nor is one misplaced block: wrap-around counts only if the
  rest of the drive fits it (`_wraps`, and in the full test no more survived than such a fake could hold, allowing for
  existing files that lie in between, and the misplaced blocks make up at least half of what was lost; a handful among
  much else gives no wrap-around and no size). Likewise the report says earlier data "was overwritten" only when
  misplaced blocks are at least half of the loss, not when there are merely some.
- **V2. An unfinished test can never read as a pass**, even if the error had no message.
- **V3. Problems that aren't the drive's fault never count against it**, while reading as well as writing: unplugged, blocked by security software or a
  policy, in use, the PC's disk full, or (full test) space taken by something else. What was written before that is still
  checked, and bad data found there does count.
- **V4. Reported errors point to a fault, silent loss to a fake.** If the drive reported errors for more than half of what
  failed, the verdict is never "Not genuine", unless wrap-around proves it. If everything fails from one point on, it is
  "Faulty, possibly fake", because some fakes may report errors above their real capacity.
- **V5. Failures only in the last few percent are a fault**, not fake capacity. That means of the drive as well as of what
  was tested: on a nearly full drive, little is tested. But then a fake couldn't have lost more either, so below 25%
  tested the report says "possibly fake" and doesn't rule one out. After an early stop this still holds: what counts is
  how much of the free space the plan still had to write after the first loss, not only what was written.
- **V6. Samples alone never decide a full test.** After stopping early, it reads back everything it wrote. If that finds
  nothing wrong, there is no verdict. Old data seen disappearing (`displaced`) must be missing in that full read too.
- **V7. Stopping early can only show that a drive is bad.** A drive can pass only if all its free space was filled and
  read back, whatever the reason for stopping (`short`).
- **V8. State only what was measured.** If something is an estimate or a likely explanation, say so. For example, the app
  doesn't look up where existing files are, so the map shows them as a separate block.

- **V9. A pass never means "genuine".** It means data was stored correctly where it was tested. The window, the report and
  the README must say so wherever they explain a pass, and must not use words such as "authentic" or "certain".
- **V10. One glitch never condemns a drive**, in any phase of either test. A wrong or failed read must show twice
  (`REREAD_MAX`). An error when writing, or when creating or opening a test file, must show three times, also "write-protected".
  If it doesn't, the report mentions it; four or more such cases (`SHAKY`) without a lasting problem give no clear result.
  No exception: every spot gets three tries, however many have failed for good already. (A shortcut to one try after four
  lasting write errors was dropped: a faulty drive's later spots may still be only glitches. The cost: a drive that
  refuses every write takes about three times as long, up to roughly 8 minutes of pauses in the quick test, plus however
  long each failed write takes.) The restore of the saved data tries just as often (three times at every spot), or a
  flaky drive could take the test data and refuse the original back.
- **V11. Data that changes isn't a reported error.** Spots that read differently each time (`unsteady`) count as bad, but
  never as errors the drive reported (V4) and never as proof that it isn't saving.
- **V12. Say what was measured, and no more.** Findings call silent loss "data lost or wrong", not "errors", which the
  drive reports (V4, V11). After an early stop they say where the loss was found (in the data written), not where it lies
  on the drive, because most of the drive wasn't tested. "Not genuine" gives the share of the reported size as "less than
  1%" rather than "about 0%". A suspiciously round size is listed among the signs in a full test's "possibly fake" verdict
  too, but it never decides a verdict (V1).
- **V13a. A "Not genuine" report never says "the first X works" or "every block read back" about a part that wasn't
  tested.** If `at_start` is False it says where the tested data began and that the part before it was not tested (and
  when that isn't known well enough, only that the first part was not tested). The verdict is unaffected: it comes from
  where the first lost data lay. Headline and capacity tile still state the real storage as an upper limit.
- **V13. Data that didn't start at the beginning proves nothing about the part before it.** In the full test, if Windows
  put the test data away from the start of the free space and nothing was kept from the first byte on, only an upper
  limit is known. The label is "Faulty, possibly fake", and the report says the first part wasn't tested and gives no capacity.

## 5. Decisions and why

These look like things to simplify. Each is there for a reason, often because something went wrong without it.

| ID | Decision | Why |
|---|---|---|
| D1 | Every 4 KB block carries a run ID and its own position | Tells data that was never stored from data that landed elsewhere, and measures the real capacity of wrap-around fakes |
| D2 | All reads and writes of test data bypass the Windows cache | Otherwise Windows returns the data from memory and a fake passes |
| D3 | The quick test writes all spots before reading any | Wrap-around shows only once later writes have landed on earlier ones |
| D4 | The full test first writes a small file twice, with different data | Detects a silently read-only drive in seconds, without filling it |
| D5 | The full test locks and dismounts the drive for a moment first (`_reset_allocation`) | Windows carries on writing where it last stopped, even after files are deleted. On a real fake, a second test started past the real memory and gave the wrong verdict |
| D6 | It then looks up where its first file really went (`_at_start`). If not at the start, it doesn't conclude that writes are ignored, says that the part before wasn't tested, and with no good data below the loss gives only an upper limit (`upper`): "Faulty, possibly fake", never "Not genuine" (V1, V13). The loss check runs wherever the data lies | D5 isn't possible while another program uses the drive, and Windows can start new files well past the start even after D5: a real fake's damaged file system put every new file 10 GiB in (the test would have run for days without an early stop), and on the same drive, freshly formatted, new files began at the next 2 GiB mark after 1.5 GiB of files. Loss is loss wherever the data lies, and a drive that keeps its data loses none, so checking is safe for good drives |
| D7 | It checks samples while filling. Once at least 25% *and* 1 GiB are gone it keeps writing until `STOP_TAIL` (4 GiB) is written past the first lost sample, or the free space ends, then stops (`CHECK_*`, `STOP_*`). If most of the lost samples were unreadable rather than wrong, it stops at once | Filling a slow "2 TB" fake takes days. The 1 GiB minimum stops a small bad patch from ending the test. The tail matters because the 90% in the verdict is a share of what was written past the first loss: a few surviving pieces (a real fake seemed to keep its newest 0.2 GB) are 12% of a 2 GB tail but 5% of a 4 GB one. Unreadable data is a fault, and more writing won't change it |
| D8 | Each sample problem must show twice | One read glitch must not end the test |
| D9 | Sample spacing doubles, so later checks revisit earlier spots | Seeing good data disappear is the proof that a drive drops old data (`displaced`) |
| D10 | Real capacity comes from where the first lost data was on the drive (`first_bad_place`) | Adding up existing files and good test data was 1 GB too high on a real card, because the files lay beyond its real memory |
| D11 | A suspicious size is a round size *at or just above* a size drives are sold as | Genuine drives can have round sizes too, but nearly always below the label |
| D12 | A suspicious size doesn't count against a drive that passed the full test | All its free space was shown to work |
| D13 | The quick test first writes one sector back unchanged | Finds security software that blocks writing while nothing has been changed |
| D14 | The quick test uses the drive letter, as the signed-in user | Needs no administrator rights, so S12 can hold |
| D15 | Edge makes the PDF. The app waits for a complete file after Edge exits, tries three times, then saves HTML | On some PCs Edge hands the job to another process and exits at once |
| D16 | Report pages have a fixed height, and page 1 uses smaller text when it is long | Text past the end of a page is cut off without warning |
| D17 | The exe bundles only the icon; build tools are pinned by hash | Smaller download, repeatable build |
| D18 | The app deletes folders itself instead of with `shutil.rmtree` (`_remove_any`) | `rmtree` joins names from the drive without checking them. A name with a drive letter in it points at the PC |
| D19 | Windows errors 5, 32 and 33 never count as drive errors in the full test (`NOT_THE_DRIVE`). A test file in use is waited for (`BUSY_*`) | A virus scanner that had a test file open made a good drive "Faulty" |
| D20 | A write error must show three times, with a pause in between (always three, even after many lasting write errors; see V10) | One glitch must not condemn a drive (V10) |
| D21 | The quick test saves all spots, then reads them all again | A drive that misreads silently would get wrong data back as its "original". A read straight after another could come from the card reader's own memory, so another spot is read in between. For the same reason, restored spots are all read again at the end |
| D22 | Wrap-around in the quick test is checked for every smaller size that fits (`_smallest_period`) | The distance found can be several times the real capacity |
| D23 | A later restore reads at most 8 unreadable spots block by block each time (`SLOW_SPOTS`) | Each failed read can take many seconds. The saved data of the rest is kept for another try |
| D24 | Test files are never compressed (`no_compression`) | On a compressed NTFS drive Windows would store less than the test wrote |
| D25 | The details file records what a spot held after its data couldn't be put back (`_note_left`) | Otherwise a later restore can't tell the drive's own garbage from new files, and could never repair the spot |
| D26 | A result records the version that ran the test (`app_version`) and every check made while filling (`check_history`), not just the last | The method has changed between versions, so a saved result is only readable with its version. Whether what a drive holds stops growing can't be seen from the last check alone. Neither affects a verdict |

## 6. Wording

- **W1.** Write for someone who has never heard of a file system. Say what happened, what it means and what to do next.
- **W2.** Say "card or USB drive" when first mentioning it, then "drive". Use "card" only for things specific to cards.
- **W3.** Use British spelling and decimal units (1 GB = 1,000,000,000 bytes), as on drive labels.
- **W4.** Show errors in plain words, never as Python or Windows codes alone, and never blank.
- **W5.** Never promise that a test finds every fake. Say "fake capacity" when that is what is meant.
- **W6.** Name Windows 11 as the only supported system. Nothing else has been tested.
- **W7.** The window, the report and the README must agree. A change to a verdict or limit usually affects all three.

## 7. What has been tested, and on what

Simulated drives (`tests/engine_smoke.py`) cover the kinds in section 3, plus errors, cancels, swaps and restores. They
can't show how Windows or a real controller behaves: D5, D10 and D15 were all found on real hardware or PCs.

| Tested for real | Result |
|---|---|
| Fake 32 GB card, 4.25 GB real, discarding (1.2.0) | Both tests: not genuine, right capacity. Full test also straight after another, with files on the card, and from the built exe |
| The same fake 32 GB card, empty (1.2.2, from Python and from the built exe) | Quick test: not genuine, about 4.3 GB, in 2.5 minutes. No saved data was left over. The first 4.2 GB, checked in full, was bit-for-bit identical afterwards. Full test: stopped early, not genuine, 4.24 GB, in 16.5 minutes, test files removed |
| Genuine 16 GB card, empty (1.2.2, from Python and from the built exe) | Quick test: passed in under a minute, reading every spot twice, and the whole card was bit-for-bit identical afterwards. Full test: passed in 7 minutes, filled completely, no errors or retries, test files removed |
| Genuine 16 GB card, empty (1.2.1, from the built exe) | Full test: passed in 7 minutes, filled completely, no errors. Quick test: passed in under a minute, and the whole card was bit-for-bit identical afterwards |
| Genuine 16 GB card (before 1.2.0) | Both tests passed. After the quick test the whole card was bit-for-bit identical |
| Failed 8 GB card, silently read-only (before 1.2.0) | Full test: detected |
| Fake "2 TB" stick (2,000,000 MiB, FAT32), about 3.42 GB real memory, empty (1.2.2 code, from Python) | Quick test: not genuine, about 4.1 GB, 4 minutes; 50 of 256 spots could not be put back (far above the real memory, where the drive holds nothing) and the saved copy was kept. Full test, stopped soon after the first loss (as before this change): 88% of the tail lost, "Faulty, possibly fake", twice with the same first-loss place to the byte. Never reported an error |
| The same stick, new rules, empty and freshly formatted | Full test: wrote 4 GiB past the first loss (8.6 GB in all, 27 minutes), 99.99% of the tail lost, "Not genuine", 3.42 GB. Earlier runs had left a few surviving blocks at the end of the data; this one had none |
| The same stick with 1.5 GiB of files on it (new rules) | Full test: Windows put the test data at 2 GiB, not at the start, yet the loss was found, "Not genuine", 3.42 GB (same place as the empty runs), 6.4 GB written, 20 minutes; the files read back identical afterwards (SHA-256) and the test folder was removed |
| The same stick before it was reformatted, test data placed 10.7 GB in by a damaged file system | Not stopped early (old rule), stopped by hand after 121 GB; with the new rule it is only simulated |
| The same stick, empty (post-PR 7 code, from Python), then with 1.5 GB of files | Full test with the files: Windows put the test data away from the start, 6.4 GB written, "Not genuine", 3.42 GB, files identical afterwards, test folder removed |
| The same stick, with 1.5 GB of files (1.2.2 code after PR 7, built exe, from a clean clone of main) | Quick test through the window: "Not genuine", about 4.1 GB, no write errors, files identical afterwards; 92 spots past the real memory could not be put back, the saved copy was deleted with the maintainer's OK |
| The same stick, with test files on it (1.2.3, built exe, two full tests on 29 December: one before PR 9, one from the final clean-clone build) | Both: "Not genuine", 3.42 GB; the files read back identical afterwards |
| Genuine 16 GB SD card in a USB reader (FAT32, empty apart from Windows' own hidden folder), 1.2.3, the exe downloaded from the public release (SHA-256 checked) | Full test: passed, 15.85 GB of 15.93 GB written and checked, 0 errors, about 3 minutes to write and 3 to read (78.4 and 80.6 MB/s). Afterwards the card held only the two small files it started with, and no test files |
| Genuine 31.46 GB stick, 1.2.3 quick test (run from the exe or from Python, the report doesn't say which) | Passed, 256 of 256 spots, about 16 minutes, writes about 0.6 MB/s, no errors. The stick already held files that wouldn't open, so this is no evidence that files survive the test |
| Security software blocking the quick test (also with the built 1.2.2 exe) | Stopped without changing anything, and the report said why. With 1.2.2, the last-opened date of a Windows system file differed afterwards, in a part the test doesn't write to; Windows had most likely updated it |

**Not yet tested on real hardware:**

- drives that report errors from one point to the end (V4)
- wrap-around fakes
- fakes that keep only the newest data, or fill as they are written to
- the HTML fallback in its current form, and most error cases
- the full test's "upper limit" result (V13) on a real drive, and a disconnect or write error during the extra writing past the first loss (both only simulated or untested)
- the built 1.2.3 exe's quick test on a genuine card that is not slow, and its full test on a genuine card that already holds files (so the not-at-start wording, V13a, and the three-tries restore have only been seen on the fake 2 TB stick)
- changes since 1.2.1 that a healthy card doesn't exercise: file names Windows doesn't allow, test files blocked or in use, running out of space,
  repeated write or read errors, a drive that locks itself part-way in either test, cancelling or swapping while deleting, and the stricter rules for keeping and restoring saved data

Update this section whenever a real drive is tested. Don't describe simulated results as real ones.

## 8. Known limits

These are accepted, not bugs. The full list is in the README under *Known limitations*.

- A genuine drive's full test takes as long as writing and reading all its free space.
- A counterfeit with its full capacity passes both tests (section 3).
- The quick test can miss small faults between spots, and the two kinds of fake in section 3.
- The full test can destroy files already on some fakes (S4), or on a drive whose record of free space is damaged.
- After a quick test of a faulty drive, the app can go on offering saved data that can't be put back, until the user
  deletes it. That is better than deleting the only copy (S9).
- Full-test files that can't be opened because the fake damaged its own file system count as read errors, so the verdict
  can be "Faulty" instead of "Not genuine".
- If the drive is used between an interrupted quick test and its restore, files saved or changed since can still be
  damaged: the restore keeps new data, but old and new pieces may not belong together.
- Card readers often give every card the same serial, so a swapped card of the same size, format and label can't always
  be noticed.
- A quick test of an unusual fake that repeats the data of its last read can say that a spot's original data was not
  put back although it was. The saved copy is then kept, so nothing is lost, but the report can call the drive worse
  than it is. (Found in the third review; not fixed, because a fix would have to tell this fake from a drive that
  really fails to store the data.)
- A genuine large drive with one silent dead area wider than the extra writing after the first loss (`STOP_TAIL`, 4 GiB),
  found by the full test's early stop, is called "Not genuine": the test stops writing before it can see the good data
  beyond. This should be very rare, and every fix would soften the verdict of real fakes (decided by the maintainer on
  2026-12-28: leave it and document it).
- A drive that refuses every write takes about three times as long to test as before (three tries at every write,
  and at every restore; V10). It is bounded and can be cancelled between spots. A stop after a long unbroken run of
  failed spots would shorten it, but changes a test rule, so it is left for the maintainer.
- The exe isn't code-signed, so Windows and antivirus programs may warn about it.

## 9. Open questions

For the maintainer to decide. Remove an entry once it is settled, and update the rules above.

- **A drive that returns garbage for every spot, then recovers.** If after a quick test no spot holds the test's data
  and most hold something else, the restore refuses to write (the "is this still the drive that was tested?" check) and
  records nothing about what the spots hold, so the saved data can't be put back later even if the drive works again, provided
  the spots really hold garbage (if they only read as garbage and then read normally again, the restore works). Recording what each spot holds would allow a later retry, but would also allow writing over a swapped card whose
  content doesn't change. Which risk is worse?
  Decided for now: only the messages change. They say that the app can't put the saved data back by itself if this is the
  drive that was tested, and that the original drive should be inserted if the drives were swapped. The restore message
  (not the end-of-test note) also gives the folder of the saved file. The rule itself is unchanged; a change to it needs a test on a real card. (Found by two reviewers in the 1.2.2 review; not changed.)
