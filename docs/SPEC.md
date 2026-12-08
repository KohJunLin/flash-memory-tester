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
  confirmations, when the test begins, and (quick test) after locking. If it isn't, change nothing, including any
  test folder on the other drive.
- **S3. Never force a lock or dismount.** Another program may have unsaved work on the drive.

**Full test**

- **S4. Existing files are never touched** unless the user ticks *Delete all files on the drive first*. If the drive
  holds files, a second confirmation is required.
- **S5. Never follow links on the drive** (junctions, symbolic links). A prepared drive could otherwise make the app
  write to or delete from the PC.
- **S6. Apart from S4's option, `FlashTester-testdata` is the only thing the test removes**, and only on the confirmed
  drive. That includes one left by an interrupted test.

**Quick test**

- **S7. Save before writing.** The original data of every spot, its checksum and its details file must be safely on the
  PC's disk before any test data is written to the drive. If the PC lacks the space, stop with nothing changed.
- **S8. Always put the data back**, also after an error, a cancel or a disconnect. Go from the highest spot to the
  lowest, so that on a wrap-around fake the real data is written last. Read each spot back.
- **S9. Keep the saved data until nothing more can be put back.** If some is left, say so first in the window and the
  report, whatever the verdict. Offer to restore it at every start, and block new tests on that drive until then.
- **S10. A later restore trusts the drive, not the saved file.** Write only over blocks that are exactly what this test
  wrote. Never write a damaged, edited, old-format or mismatched copy. The one exception is spots that can't be read:
  they get their saved content back, and only if nothing else shows it is a different drive.
- **S11. Spots that couldn't be read when saving are never written to.**

**App and report**

- **S12. Never run as administrator.** Nothing needs it.
- **S13. Never suggest a lasting security exception.** Recommend the full test first. If an exception is still wanted: only
  for the official download, from a folder only administrators can change, and removed afterwards. Keep this advice
  general, not about one product.
- **S14. Text from the drive or typed by the user is untrusted.** Clean it (`clean_text`) and escape it (`esc`) in the
  report. The report allows no scripts and loads nothing.
- **S15. Keep private details out of saved results**: no file names from the drive and no device serial.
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
| Passed for the part tested | As above, but the drive letter covers less than 90% of the device |
| Passed, but possibly fake | Quick test passed, but the size is suspicious (`suspicious_size`) |
| Not genuine (fake capacity) | Evidence of *missing* memory: a working part then (almost) all silently lost, wrap-around, or old data seen disappearing |
| Faulty | Errors that don't fit a fake |
| Faulty, possibly fake | Faulty, and one of: a suspicious size (quick test), at least 25% silently lost, or the pattern of a fake but mostly with reported errors (`errors_from`) |
| Faulty (not saving data) | Nothing written was kept, not even at the start |
| Test incomplete | Cancelled, disconnected or failed part-way; covers only what was checked |
| Test could not run | Stopped before anything was checked |

- **V1. "Not genuine" is an accusation** that people take to sellers. Use it only with evidence of missing memory.
  A suspicious size, the brand or the speed is never enough.
- **V2. An unfinished test can never read as a pass**, even if the error had no message.
- **V3. Problems that aren't the drive's fault never count against it**: unplugged, blocked by security software or a
  policy, in use, or the PC's disk full.
- **V4. Reported errors point to a fault, silent loss to a fake.** If the drive reported errors for more than half of what
  failed, the verdict is never "Not genuine", unless wrap-around proves it. If everything fails from one point on, it is
  "Faulty, possibly fake", because some fakes may report errors above their real capacity.
- **V5. Failures only in the last few percent are a fault**, not fake capacity.
- **V6. Samples alone never decide a full test.** After stopping early, it reads back everything it wrote. If that finds
  nothing wrong, there is no verdict.
- **V7. Stopping early can only show that a drive is bad.** A drive can pass only if all its free space was filled and
  read back.
- **V8. State only what was measured.** If something is an estimate or a likely explanation, say so. For example, the app
  doesn't look up where existing files are, so the map shows them as a separate block.

- **V9. A pass never means "genuine".** It means data was stored correctly where it was tested. The window, the report and
  the README must say so wherever they explain a pass, and must not use words such as "authentic" or "certain".

## 5. Decisions and why

These look like things to simplify. Each is there for a reason, often because something went wrong without it.

| ID | Decision | Why |
|---|---|---|
| D1 | Every 4 KB block carries a run ID and its own position | Tells data that was never stored from data that landed elsewhere, and measures the real capacity of wrap-around fakes |
| D2 | All reads and writes of test data bypass the Windows cache | Otherwise Windows returns the data from memory and a fake passes |
| D3 | The quick test writes all spots before reading any | Wrap-around shows only once later writes have landed on earlier ones |
| D4 | The full test first writes a small file twice, with different data | Detects a silently read-only drive in seconds, without filling it |
| D5 | The full test locks and dismounts the drive for a moment first (`_reset_allocation`) | Windows carries on writing where it last stopped, even after files are deleted. On a real fake, a second test started past the real memory and gave the wrong verdict |
| D6 | It then looks up where its first file really went (`_at_start`). If not at the start, it doesn't stop early or conclude that writes are ignored | D5 isn't possible while another program uses the drive |
| D7 | It checks samples while filling and stops once at least 25% *and* 1 GiB are gone (`CHECK_*`, `STOP_*`) | Filling a slow "2 TB" fake takes days. The 1 GiB minimum stops a small bad patch from ending the test |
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
| Genuine 16 GB card, empty (1.2.1, from the built exe) | Full test: passed in 7 minutes, filled completely, no errors. Quick test: passed in under a minute, and the whole card was bit-for-bit identical afterwards |
| Genuine 16 GB card (before 1.2.0) | Both tests passed. After the quick test the whole card was bit-for-bit identical |
| Failed 8 GB card, silently read-only (before 1.2.0) | Full test: detected |
| Security software blocking the quick test | Stopped with nothing changed, and the report said why |

**Not yet tested on real hardware:**

- drives that report errors from one point to the end (V4)
- wrap-around fakes
- fakes that keep only the newest data, or fill as they are written to
- the HTML fallback in its current form, and most error cases

Update this section whenever a real drive is tested. Don't describe simulated results as real ones.

## 8. Known limits

These are accepted, not bugs. The full list is in the README under *Known limitations*.

- A genuine drive's full test takes as long as writing and reading all its free space.
- A counterfeit with its full capacity passes both tests (section 3).
- The quick test can miss small faults between spots, and the two kinds of fake in section 3.
- Card readers often give every card the same serial, so a swapped card of the same size, format and label can't always
  be noticed.
- The exe isn't code-signed, so Windows and antivirus programs may warn about it.

## 9. Open questions

For the maintainer to decide. Remove an entry once it is settled, and update the rules above.

None at the moment.
