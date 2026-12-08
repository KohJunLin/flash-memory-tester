# Working on Flash Memory Tester

A Windows 11 app (Python, tkinter) that checks SD cards and USB drives for fake capacity and faults. It writes to
people's drives, so mistakes can destroy data.

**Read [docs/SPEC.md](docs/SPEC.md) before changing `flashtester/`.** It has the safety rules (S), verdict rules (V),
the reasons behind odd-looking code (D) and the wording rules (W). The README's Part 2 describes how it all works.

## Where things are

- `flashtester/winio.py`: Windows API access
- `flashtester/engine.py`: the tests; measures only
- `flashtester/report.py`: decides the verdict (`analyse`) and makes the report
- `flashtester/app.py`: the window
- `tests/`: simulated drives and sample reports

The app uses only the Python standard library. Don't add runtime dependencies.

## Ask the maintainer first

Approval covers only the action it was given for.

- Pushing, publishing a release, or changing repository settings
- Writing to, testing, wiping or formatting a real drive. Confirm the drive letter, and what is on it
- Weakening a safety rule, or adding anything that uses the network or needs administrator rights

## Checking a change

```powershell
python -m tests.engine_smoke "$env:TEMP\fmt-engine"
```

```powershell
python -m tests.sample_reports "$env:TEMP\fmt-samples"
```

- `engine_smoke` must end with `ALL PASSED`. Add a check for every bug fixed and every new verdict path.
- After changing the report, open the sample PDFs and look at them. The script doesn't notice text that is cut off or
  overlapping. Add a sample for any new layout.
- Changes to how drives are written, locked or read need a real drive too. Simulations have missed real problems.
- Scripts that run a long test outside the app must call `app.keep_awake(True)`, or the PC may go to sleep.
- Say plainly what was tested on real hardware and what was only simulated.

## Keeping things in step

- A changed rule, limit or decision: update `docs/SPEC.md` in the same commit.
- Changed behaviour: update the README, both the part for everyone and the technical part.
- Never put personal details, PC-specific paths, or real serial numbers in the repository, reports or release notes. The
  repository is public. Check screenshots for brands and names.

## Releasing

Only when the maintainer asks.

1. Set the version in `flashtester/__init__.py` and the README, and commit.
2. Build from a clean clone with `build.ps1`, not in the working folder: the maintainer may be running the copy in `dist`.
3. Run the checks, then test the built exe, not just the Python code.
4. Push, then create the release `vX.Y.Z` from that commit with the three files in `dist`: the exe, `LICENSE` and
   `THIRD-PARTY-NOTICES.txt`.
5. In the notes, say in plain words what changed, what was tested and what wasn't, and give the exe's SHA-256.
6. Download the exe from the public link and check that its SHA-256 matches.

Published releases and their tags aren't changed. Fix a problem with a new version.
