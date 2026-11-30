# Quickstart

From an Applitools Autonomous run to a locked PDF execution record, on your own machine, with
Python and nothing else: no browser login, no Node. (The review page for URL-list runs has its own
small web server, installed with the rest; a custom-flow run never starts it.)

If something goes wrong, jump to [When it goes wrong](#when-it-goes-wrong).

---

## What you get

You give it one run: the address of its results page in Applitools Autonomous, or its run id.
It writes these files into `out/`, named after the run and the first eight characters of its id:

| File | What it is |
|---|---|
| `<run>-Execution-Report.pdf` | **The execution record.** One row per step, a result against each, the record's own verdict printed beside Applitools' status. Locked: anyone can open, print and copy text from it, and editing is switched off. The `.sha256` beside it shows whether a copy has been changed. |
| `<run>-Execution-Report.pdf.sha256` | The PDF's fingerprint. File it with the PDF. |
| `<run>-Comparison.pdf` (+ `.sha256`) | The page comparison record: every difference Applitools found, by page. Locked the same way. |
| `<run>-Comparison-comparisons.csv`, `-defects.csv`, `-occurrences.csv` | The same comparisons as three spreadsheets. |
| `<run>-Results.html` and its `-Results-screens/` folder | A plain web page of the run for reading on screen. Not locked. Move the page and its folder together, or the pictures break. |
| `run-<id>-bundle.json` | Everything that was read from Applitools, kept so the records can be rebuilt without the internet. |

`docs/CUSTOMER-README.md` explains how to read the execution record.

---

## Step 1: Open a terminal in this folder

On a Mac: open **Terminal**, type `cd ` (with a space), drag this folder onto the window and
press **Enter**. Every command below is typed in that window.

Do not double-click `menu` in the Finder. macOS refuses it ("Apple could not verify 'menu' is
free of malware") because it is a downloaded script that Apple has not signed. Typed in
Terminal as `./menu`, the same file runs, even after a double-click was refused.

### On Windows

1. Install Python 3 from [python.org](https://www.python.org/downloads/windows/). On the
   installer's first screen, tick **Add python.exe to PATH**. (The Python that the Microsoft
   Store offers to install when you type `python` also works, but python.org's is the tested one.)
2. If the package came as a zip you downloaded, Windows may mark its files as "from the
   internet" and refuse to run them. Before unzipping, right-click the zip, choose
   **Properties**, tick **Unblock** and press **OK**. If you unzipped it already, open
   PowerShell in the folder and type `Get-ChildItem -Recurse | Unblock-File`.
3. Unzip it, open the folder and **double-click `menu.cmd`**. It does Steps 2 and 3 below for
   you and then opens the menu, the same as `./menu` on a Mac. From a PowerShell window in the
   folder, `.\menu.ps1` does the same. If the window shows a problem, it stays open until you
   press a key.

Where a command below says `.venv/bin/python3`, on Windows type `.venv\Scripts\python.exe`.

## Step 2: One-time setup

The fastest way is the launcher, which does Steps 2 and 3 for you and then opens the menu:

```bash
./menu
```

The first time on a machine it takes a minute. It then asks for your account id and read key
(Step 3) and checks them. If Applitools refuses a key, it says why and asks for the keys again.
After that it goes straight to the menu.

To do it by hand instead:

```bash
python3 -m venv .venv
.venv/bin/python3 -m pip install -r requirements.txt
```

Always type `.venv/bin/python3`, never plain `python3`, in the commands that follow. The plain
one is the Mac's own Python, which does not have the packages.

Check it:

```bash
.venv/bin/python3 src/report.py --check
```

The lines `python` and `packages` must say `ok`. The key lines say `FAIL` or `?` until Step 3 is
done. That is expected.

## Step 3: Put your Applitools keys in a file

You need two values:

- **Account id**: open any page of Autonomous and copy the value after `accountId=` in the address.
- **Read key**: in Applitools, open API key settings and copy a key that has **read**
  permission. A key that can only *execute* tests cannot read results.

Create a file called `.env` in this folder holding these two lines, with your values:

```
APPLITOOLS_API_KEY=your-read-key
APPLITOOLS_ACCOUNT_ID=your-account-id
```

Then lock it so only you can read it, and check again:

```bash
chmod 600 .env
.venv/bin/python3 src/report.py --check
```

Every line should now say `ok`, and the last line says `Setup is complete.` The key is never
printed, by this check or by anything else here.

## Step 4: Copy the run's address from Applitools

In Autonomous, open the run's results, or any test inside it, and copy the address from the
browser. It contains `/results/` followed by the run id. The run id alone works too.

## Step 5: Make the records

```bash
.venv/bin/python3 src/report.py "https://autonomous.applitools.com/.../results/<run id>/tests?accountId=..."
```

Keep the quotes: the address contains `&` and `?`, which the terminal would otherwise misread.

It fetches the run with its screenshots, then builds the two PDFs, the CSVs and the results
page, and prints where each one went. Its last lines are the **Run reading**: Applitools' status
for the run, and on the line below it the record's own verdict. The two can differ. For example,
a run whose pages were all saved as new baselines reads *Passed* in Applitools and *Baseline
established* in the record, because nothing was compared.

**Or use the menu.** Type `./menu` (or `.venv/bin/python3 src/menu.py`). Move to the run with
**↑ ↓** and press **Enter**. On a custom flow that opens the execution record, making it first if it
is missing; a custom flow gets only that record, with no page comparison, CSVs or results page. On a
URL-list run, **Enter** again on *Open the execution record (PDF)* makes the records if they are
missing and opens the PDF. Or press **p** for the run's files: **Enter** on a file opens it, **g**
makes the records again.

## Step 6: Send the record

Send `<run>-Execution-Report.pdf` together with its `.sha256` file. Add the comparison PDF and
the CSVs if the reader works from differences page by page.

---

## Making the records again later

Pass the bundle instead of the address:

```bash
.venv/bin/python3 src/report.py out/run-<id>-bundle.json
```

It first reads the run again from Applitools, into a new bundle beside the old one, because
reviewers can add or change notes on a run long after it finished. The bundle you named is never
written over. Add `--offline` to build from the file exactly as it stands. With no key or no
account id it builds offline on its own and says which one was missing.

---

## The menu's keys

The menu lists every run in `out/`, and after **r**, every run in your account (newest first).
The bottom line of each screen names its keys.

| Key | What it does |
|---|---|
| **↑ ↓** (or **k j**) | Move. **PgUp PgDn** move a page, **< >** jump to the top or bottom. |
| **Enter** | On a custom flow: open its execution record, its only file (made first if missing); there **g** makes it again and **l** shows report.py's output. On any other run, what to do with it: **Open the execution record (PDF)**, **Open the results page (HTML)**, **Open the review page** (URL-list runs only), **All files…**, **Make the records again**. An open line makes the records first only if that file is missing. |
| **p** | The run's files. Makes the records first if they are missing. Not on a custom flow, which has one file. |
| **s** | Stop the review page's server for the run (URL-list runs only). |
| **r** | Read the account's list of runs from Applitools again. |
| **i** | Write `out/index.html`, one page linking every run and every file, and open it. |
| **/** | Search the list. Type to filter it as you go: run name, run id, status, run file or start time; every word must match. **Enter** keeps the filter, **Esc** cancels; **Esc** on the list clears it. Every key then acts on the highlighted run of the filtered list. |
| **?** | Help, on every screen: that screen's keys first, then what each action does, every Make-screen choice and what it means, the other screens' keys and each script's flags. **?**, **b** or **Esc** closes it, back where you were. |
| **q** | Quit. |

On the files screen: **Enter** opens the file under the cursor, **g** makes the records again
(the same as Step 5), **l** shows report.py's full output, **b** goes back. For a URL-list run,
**f** saves a locked copy of the review page and **e** zips it for sending; on any other run they
do nothing and are not shown.

**Make the records again** (and **g**) opens the Make screen first: one line per choice (Protocol
or Full execution record, which screens it embeds, how comparison pictures are laid out, the defect
register kept or left out, Locked or Unlocked, read the run again or build from the file here),
changed with **← →**; **Enter** on **Make them** makes the records. The first value of each line is the
default, and **Will run:** shows the exact command. An Unlocked make is saved as `…-UNLOCKED.pdf`
beside the locked record, never over it. Press **?** there for what each value means.

Making the records happens inside the menu: a spinner counts the seconds (**Esc** cancels), then
the menu shows report.py's own **Applitools status** and **Record verdict** lines word for word.
The full output is kept in `out/.menu-logs/`; if report.py fails, the menu opens it for you
(**↑ ↓ PgUp PgDn** scroll, **b** goes back).

The review page (URL-list runs) is served by its FastAPI + uvicorn server, which `requirements.txt`
installs. This guide does not cover the review page itself.

`.venv/bin/python3 src/menu.py --help` prints the same help as **?**, and `src/menu.py --search TEXT` prints only the runs that match. Run with no terminal attached
(down a pipe, in a scheduled job), the menu prints the list once and stops.

---

## When it goes wrong

| What you see | What it means | What to do |
|---|---|---|
| `FAIL python` | The command used the Mac's Python, not this folder's. | Type `.venv/bin/python3`, not `python3`. If `.venv` does not exist, do Step 2. |
| `FAIL packages -- Not installed in .venv: ...` | The setup did not finish, or the Mac's Python was upgraded since. | Re-run both lines of Step 2. It is safe to repeat. |
| `FAIL APPLITOOLS_API_KEY` or `FAIL APPLITOOLS_ACCOUNT_ID` | `.env` is missing, or does not have that line. | Step 3. The name before `=` must be spelled exactly. |
| `FAIL key -- This key cannot read results` | The key is execute-only, or is not a valid key (copied short, or from another product). | Get a key with **read** permission (Step 3). `./menu` asks *Type the account id and read key again?* right after this line: press Enter and paste the new key. |
| `? key -- Could not check the key` | Applitools did not answer. That is the network, not the key. | Check the connection and run the check again. |
| `... does not exist` or `404` when fetching | The key's team does not contain this run, or the id is wrong. | Open the run in Applitools, see which account it belongs to, and use a read key from that team. |
| `does not name a run` | What you pasted has no run id in it. | Copy the address of a results page (it contains `/results/`), or the run id itself. |
| `The run arrived incomplete ... Nothing was built.` | Some of the run could not be read this time. No record is made from part of a run. | Run the same command again. It reads only what is missing. |
| `locked: run ... is already being fetched on this computer` | Another fetch of the same run is still going. | Wait for it to finish, then run yours again. |
| `--offline builds from a bundle file that already exists` | `--offline` was given with an address or run id. | Drop `--offline`, or pass a `run-*-bundle.json` file. |
| `(replaced the shell's APPLITOOLS_API_KEY)` | Your terminal also had a key set. The one in `.env` was used. | Nothing, if `.env` holds the key you meant. |
| The results page shows broken pictures | The page was moved without its `-Results-screens` folder. | Keep the page and its folder side by side. |

---

## Words you will see

- **Bundle**: the `run-*-bundle.json` file. Everything read from Applitools for one run. The
  records are built from it, so it is the source of truth.
- **Execution record**: the locked PDF. The document you file.
- **Applitools status**: what Applitools reported for the run, printed as Applitools said it.
- **Record verdict**: what this tool works out from the run's own steps, printed beside the
  Applitools status and never instead of it. When a run holds more than one state, the least
  settled one wins, in this order: *Incomplete*, *Failed*, *Unresolved*, *Baseline
  established*, *Passed*. The record never reads as more settled than the run was.
- **Unresolved**: Applitools found a difference and nobody has accepted or rejected it yet.
  The record never counts it as passed or failed.
- **Did not run** (aborted, skipped): the step never ran, so it has no result. The record never
  counts it as a failure.
- **Locked**: the PDF is encrypted with editing, annotation and page assembly switched off, so
  a PDF reader will not change it. Unless you set an owner password yourself (see README.md),
  nobody holds the password, including whoever built it. The lock is not proof on its own: PDF
  tools exist that remove it. What shows a changed copy is the `.sha256` fingerprint, below. To issue a corrected record, build it again from the bundle.
- **`.sha256`**: the fingerprint of one PDF file. If the file is changed, the fingerprint no
  longer matches.
