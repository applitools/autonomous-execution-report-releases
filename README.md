# Applitools Autonomous execution records: the Python package

Turns one Applitools Autonomous run into a locked, tamper-evident PDF execution record, a page
comparison record with its CSVs, and a plain results web page. Python only: three packages from
PyPI for the records plus FastAPI and uvicorn for the review page's server (URL-list runs only),
no Node, no browser login.

New to this? Read [QUICKSTART.md](QUICKSTART.md). It assumes nothing and lists every failure
this tool is known to produce. This file assumes you know your way around a terminal.

## Install

```bash
python3 -m venv .venv
.venv/bin/python3 -m pip install -r requirements.txt     # reportlab, pikepdf, pillow
.venv/bin/python3 src/report.py --check                  # python, packages, keys, key permission
```

Use the virtualenv. On macOS the bare `python3` is either Xcode's 3.9 without the packages or
a Homebrew build that refuses `pip install` (PEP 668). `report.py` checks that it runs from
`.venv` in this folder and says so if it does not. Tested on Python 3.14.

`./menu` does the same setup on first run, asks for the keys once, writes `.env`, runs
`--check`, and opens the menu. If the check refuses the keys (a wrong key, or one without read
permission), it asks for them again, as often as it takes; `n` stops it.

### Mac: run `menu` from Terminal, never double-click it

macOS refuses to open a downloaded script on a double-click ("Apple could not verify 'menu' is
free of malware") because `menu` is not signed by Apple. From Terminal it runs: open
**Terminal**, type `cd ` (with a space), drag the unzipped folder onto the window, press
**Enter**, then type `./menu` and press **Enter**. Having been refused once does not matter.

### Windows

Install Python 3 from python.org with **Add python.exe to PATH** ticked. Then double-click
`menu.cmd`, or run `.\menu.ps1` in PowerShell (5.1 or 7): the same steps as `./menu`, with
`.venv\Scripts\python.exe` in place of `.venv/bin/python3`. `menu.cmd` runs `menu.ps1` with
`-ExecutionPolicy Bypass` and keeps its window open when something failed. Under Git Bash,
`./menu` works too. A downloaded zip's files may be blocked: before unzipping, right-click the
zip, Properties, Unblock; or, in the unzipped folder, `Get-ChildItem -Recurse | Unblock-File`.
`requirements.txt` adds `windows-curses` on Windows, where Python ships no `curses` for the menu.

### Keys

`report.py` reads `APPLITOOLS_API_KEY` and `APPLITOOLS_ACCOUNT_ID` from `.env` in this folder,
then from the shell. A value in `.env` wins, and the command says by name which shell values it
replaced. The key is never printed, never written into a bundle and never included in a saved
URL. Every line the generators print passes through a redactor first.

The key needs **read** permission. An execute-only key gets 403 on every read, which looks like
"the run does not exist". To see a key's permissions:

```bash
curl -s -H "X-Eyes-Api-Key: $APPLITOOLS_API_KEY" \
  https://eyes.applitools.com/api/v1/auth/api-key-validation
```

Look for `read` in `permissions`. A 404 on a run with a read key means the key's team does not
contain the run.

`fetch_run.py` run on its own reads no `.env`. Export the two variables in the shell first, or
use `report.py`.

## The commands

All take `--help`.

| Command | What it does |
|---|---|
| `src/report.py <result URL \| run id \| bundle.json>` | **The one command.** Fetches the run with its screens, then writes the bundle, both locked PDFs, the three CSVs and the results page into `out/` (`-o DIR` for elsewhere), and prints the run reading. A custom flow (every test in the run a custom flow) gets the execution record only: no page comparison, CSVs or results page. |
| `src/report.py --check` | Verifies setup: python, packages, both variables, and that the key can read. Exit 0 when all are `ok`. |
| `src/report.py --refresh` | Reads the account's list of runs into `out/` and prints it. Fetches no run, builds no record. |
| `src/menu.py [OUT_DIR]` | Full-screen list of runs: those in `out/` and those the account listed at the last refresh. On a custom flow, Enter opens its execution record (making it first if it is missing), `g` makes it again and `l` shows report.py's output; it has no other files and no `p`. On any other run, Enter offers what to do with the run: open the execution record (PDF), open the results page (HTML), open the review page (URL-list runs only; the cursor starts there for them and on the execution record for a custom flow), all files, make the records again (through the Make screen: Protocol or Full, screens, picture layout, register, Locked or Unlocked, read again or not; `Will run:` shows the command); an open line makes the records only if that file is missing. `p` lists a run's files (making the records first if missing), `g` makes them again, `l` shows report.py's output (kept in `out/.menu-logs/`; it opens by itself when report.py fails), `s`/`f`/`e` stop the review server, save a locked copy, zip the review (URL-list runs only), `r` refreshes, `i` writes `out/index.html`, `/` searches the list (Enter keeps the filter, Esc clears it). `?` on any screen opens the help at that screen's keys, with every Make-screen value defined and each script's flags; `src/menu.py --help` prints the same help. Down a pipe it prints the list once and stops; `--search TEXT` prints only the runs that match. |
| `src/execution_report.py BUNDLE -o PDF` | The execution record alone. `--format protocol` (default) or `full`; `--screens after\|main\|all\|none\|2,4,6`; `--diff-layout stack\|crop\|shrink`. |
| `src/compare_report.py BUNDLE -o PDF` | The page comparison record and its three CSVs. `--arms host=production,host=migrated` names the estates; `--abridged` drops the defect register and says so on page 1. |
| `src/compare_export.py BUNDLE -d DIR` | The three CSVs alone, with no record built. |
| `src/html_report.py BUNDLE -o PAGE.html` | The results page alone. Its screens go in `PAGE-screens/` beside it. |
| `src/fetch_run.py (--run ID \| --plan ID \| --test ID) --images -o BUNDLE` | Fetch only. `--plan` and `--test` *execute* first and wait (`--interval`, `--timeout`), so they need a key that can execute. `--new-only` refuses to write over an existing file. |

Prefix each with `.venv/bin/python3`.

### Exit codes

`report.py`: 0 built; 1 a setup check failed; 2 nothing to build (bad target, missing key,
unreadable bundle, `--offline` without a bundle); 3 the run arrived incomplete, the bundle is
kept and nothing was built (run it again to read only what is missing); 143 the fetch was
cancelled; otherwise the failing generator's own code.

`fetch_run.py`: 0 complete, 3 partial (bundle written), 75 the same run is already being
fetched on this computer, 1 anything else.

### Rebuilding from a bundle

`report.py out/run-<id>-bundle.json` re-reads the run from Applitools into a **new** file
(`run-<id>-bundle.<UTC time>Z.json`) and builds from that. Notes left in Applitools can change
long after a run ends, and a rebuild from the old file would reprint them as they stood when it
was fetched. `--offline` builds from the named file as it stands. With no key or no account id
it falls back to offline by itself and says which one was missing. Records are named after the
run and its id prefix, so a rebuild overwrites that run's records and never another run's.

## The three honesty rules

These are the product. Any output that breaks one is a bug.

1. **A pass is printed only when it is known, and labelled with what established it.**
   Applitools' documented API reports pass and fail per run, not per step. A step's result is
   *Reported*, *Attributed*, *Derived* or *Observed*, or else *Not reported*.
2. **Did not run is not failure, and Unresolved is never rounded.** An aborted or skipped step
   has no result. A difference nobody has accepted or rejected stays Unresolved; it is never
   counted as a pass or a fail.
3. **Every embedded screen is re-hashed against the name Applitools gave it.** A screen whose
   bytes do not match is not embedded, and the fetch says so. A digest proves where the bytes
   came from, not who approved them.

The record's verdict is worked out from the bundle and printed **beside** Applitools' status,
never instead of it. The least settled state wins: `Incomplete > Failed > Unresolved > Baseline
established > Passed`.

`docs/CUSTOMER-README.md` is the contract with the person who reads the record.

## Locking and digests

Each PDF is AES-256 encrypted with no user password, so anyone can open it. Modify, annotate,
fill-form and assemble are denied; print and text extraction stay on. A SHA-256 of the bundle
prints on the record's last page, and a SHA-256 of the PDF goes in the `.sha256` sidecar.

The owner password is the whole lock, so there is no default:

| Source | When |
|---|---|
| `--owner-password` | Only if passed. It lands in your shell history. |
| `APPLITOOLS_PDF_OWNER_PASSWORD` | If set and not empty. |
| A random one, discarded at the end of the build | Otherwise. Nobody holds the password, including whoever built it. |

The lock switches editing off in a PDF reader. It is not proof against change on its own:
PDF tools exist that remove it without the password. A changed copy is shown by the `.sha256`
file written beside each PDF, which stops matching.

The build prints which route it took and never the password. To reissue a record, rebuild it
from the bundle. The bundle digest is reproducible from the same bundle. The PDF digest is not:
every build stamps a new creation time and a new encryption key, so it only proves that the
file you issued has not been changed. `--no-lock` writes an unencrypted PDF, for drafts.

## Layout

```
menu                     launcher: one-time setup, keys, --check, then the menu
src/report.py            the one command
src/menu.py, src/tui.py  the menu (tui.py is the full-screen driver)
src/execution_report.py  bundle -> execution record PDF (src/protocol_report.py draws the protocol format)
src/compare_report.py    bundle -> page comparison PDF + CSVs
src/compare_export.py    bundle -> the three CSVs
src/html_report.py       bundle -> results page
src/fetch_run.py         Applitools -> bundle (+ screens into images/)
src/record_verdict.py    the record's own verdict
src/api.py               Applitools calls, .env loading, key redaction
docs/CUSTOMER-README.md  how to read the execution record
out/                     everything generated
images/<run>/<test>/     downloaded screens, named by their SHA-256 (created by the first fetch)
```

`out/` can always be rebuilt from a bundle without the internet. `images/` cannot: it is the
evidence, and fetching it again needs a read key and the run still existing in Applitools.

## The review page

The migration review page (the interactive production-against-staging review) ships in this
package with its main server, `src/review_asgi.py` on FastAPI + uvicorn, both installed by
`requirements.txt`. The menu offers it only for URL-list runs; a custom-flow run never starts it.
This file does not cover the page itself.
