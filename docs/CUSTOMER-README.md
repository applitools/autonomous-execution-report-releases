# Execution Report: what it is and how to read it

This explains the execution report that gets generated after a test run, where each piece of it comes from, and what still needs to be decided on your side. It's meant to sit alongside the report itself so anyone reading the record later, including an auditor, can tell what the document is asserting and on what basis.

## What it is

A locked, read-only PDF record of one test run, laid out in the same shape as your protocol: one row per step, with a result and descriptive text against each, plus a header carrying the title, the date it ran, the product version under test, and the browser and version.

It's generated per run, not continuously. The intent is that you produce one when you're doing release testing and file it, rather than after every nightly execution.

**Scope.** This document is about the PDF execution record of a test run. It is not the record of a site migration review: for a migration (production against a new site), the record is the finalized review file, one read-only HTML page, explained in `docs/USER-GUIDE.md`.

## The record's verdict

Page 1 prints the record's own one-word verdict for the run, beside Applitools' status for it, never instead of it. The two can differ, and both are shown so you can see why.

The least settled state wins, in this order:

| Verdict | When |
|---|---|
| Incomplete | A step did not run, or its outcome could not be established, or Applitools counted a failure or abort that no row accounts for, or a page was never served. |
| Failed | A step failed. |
| Unresolved | A visual checkpoint found a difference that is waiting on a human verdict. |
| Baseline established | Nothing was compared: every screen was saved as a new baseline. Applitools reports this as Passed, because every step ran; the record says what it is. |
| Passed | Every step ran and passed, nothing waits on a verdict, and the run did not only save new baselines. |

So one step that did not run makes the whole record read Incomplete, whatever the others say. The record never reads as more settled than the evidence.

## The header

Seven of the header fields come straight from the Applitools results API for the run: date, application, run name, duration, overall status, the run id, and the browser, OS, device and viewport for each environment.

Two are worth knowing about specifically:

**Product version tested.** Applitools has no way to know which version of the application under test it's pointed at. That has to come from the test itself, as a test data variable. Until it does, the field prints "Not reported" rather than guessing. This one hasn't changed and won't until the test emits it.

**Browser version.** This one has changed since the first draft. The documented API returns a browser name (Chrome, Edge) with no version number anywhere. We've since found the version is available from a different Applitools endpoint — one they don't document — and the report now fills it in when it's there. See "A dependency I want to be upfront about" below, because that's not a free win. If it isn't available, the field still says the version wasn't reported rather than leaving it blank and letting a reader assume.

I'd rather those fields say "not reported" than quietly show something that looks authoritative and isn't.

## The step table

**Step numbers match the Applitools UI.** If the run banner says it failed at step 24, row 24 of the report is that step. Worth knowing: a reusable flow (a "run Login" step, say) expands into several steps when it executes, so it shows as a range like 2 to 6 rather than a single number. That's the same numbering you'll see on screen if you open the run.

**Result values:**

| Value | Meaning |
|---|---|
| Pass | The step ran and passed. |
| Fail | The step ran and failed. |
| Aborted | The step never ran, because the run had already stopped. |
| Skipped | The step never ran, usually a conditional branch that wasn't taken. |
| Unresolved | A visual checkpoint found a difference and is waiting on a human verdict. Not a pass, not a failure. |
| Pass or skipped | Nothing before the failure failed, but the data doesn't say which of these steps ran. Each one is either a pass or a step that didn't execute. |
| Indeterminate | The totals don't resolve to a single answer for this step, and the report won't pick one. |
| Not reported | The outcome couldn't be established from the data available. |

The last three deserve a note. **Pass or skipped** and **Indeterminate** both exist because the report refuses to round an ambiguity into a pass. They appear when the run data narrows a step's outcome to a small set without pinning it down — typically a reusable flow where the totals say one execution was skipped but not which one. The report explains each occurrence in a note under the table. For a release record I'd resolve them rather than file them: a verification that may not have executed cannot be claimed as a verification. They should get rarer as step-level data improves.

The distinction I'd flag for your QMS: **Aborted and Skipped are not failures.** They mean the step didn't execute. Neither is a defect, but neither is a verification either, which matters more for your purposes than it does for most people's. A step that didn't run can't be claimed as evidence that a requirement was met.

**Unresolved needs a rule.** Your protocol has a pass/fail column and nothing else, so unresolved doesn't map onto it. The report won't call it either one. Practically this means a reviewer accepts or rejects the visual difference, and the record gets regenerated afterward. That's a human review gate with a timestamp and a named reviewer, which I think is defensible for CSV, but it's your call how to word it in your procedure. The report will keep refusing to guess.

## Where each result comes from

Every row says which of four things established it, because for your purposes the basis matters as much as the value:

**Reported.** Applitools' own per-step execution record gives the status for that step directly. This is the strongest basis in the file and it's new since the first draft — it's what closed most of the gap described below. Read the dependency note before you lean on it.

**Attributed.** The run's issues list names that exact step and gives the error. Failures are individually attributable this way even without the above.

**Derived.** The result follows by arithmetic from the totals of the test the row falls in. For example, if the API reports that all twenty-three action steps passed, then each one passed, and the row says so and says why. Where the arithmetic doesn't resolve to a single answer, the row doesn't pretend it does.

**Observed.** Someone read the run in the Applitools UI and recorded what they saw, with their name and the date. This is a human observation, and the report labels it as one rather than dressing it up as machine output.

Anything none of those establish reads **Not reported**. The report never infers a pass from silence.

**When two of them disagree**, the row says **CONFLICTING EVIDENCE** and prints both. That should be rare, and if you see it I'd want to know. The alternative — picking one quietly — is the kind of thing that makes a record untrustworthy in exactly the situation where it matters.

The original version of this document said the API reports passes only in aggregate, so a report built from it could establish failures individually but not passes. That was accurate for the documented API and it's why the "Derived" category exists. It's no longer the whole picture, which is good news with a caveat attached.

## A dependency I want to be upfront about

The per-step statuses, the browser version and the screenshots all come from an Applitools endpoint that **Applitools does not document**. We found it by capturing what their own Test Analyzer screen calls when you open a run, and confirmed it works with an ordinary API key.

It works, it's automatable, and the data it returns cross-checks correctly against the documented totals four different ways. We checked that carefully before relying on it.

But undocumented means exactly what it says: Applitools has made no commitment to keep it working, and it could change without notice. So:

- **Any report built on it says so, in the provenance section, automatically.** The generator adds that paragraph itself. It can't be switched off to tidy up the page, and it shouldn't be.
- **If it stops working**, the report doesn't break or start guessing — it falls back to Attributed and Derived and marks the rest "Not reported", which is what it did before we found it.
- **Asking Applitools to either document it or tell us what to use instead is on my list** — it's written up as an open ask on our side. Until that's resolved, I'd treat the step-level detail as excellent evidence that carries a stated caveat, rather than as a contractual guarantee.

I'd rather you hear this from me now than discover the caveat in a footnote during an audit.

**The durable fix is still instrumentation.** If each verify point in the test emits its own record (step id, pass or fail, descriptive text, timestamp) through an API step, then every row is established directly, from your own test, with no dependency on an undocumented endpoint and no derivation. That's also the only route to requirement IDs and to meaningful descriptive text per step, and it's the same mechanism that would write results back into your own requirements system, so it isn't separate work. It's still the thing I'd want in place before you treat one of these as a release record.

## About the screenshots

The report embeds screens from the run, each with its verification verdict. Two things to understand about them, because the distinction is easy to get wrong and I got it wrong once already:

**They're verified, not asserted.** Applitools stores screens under a name that is a cryptographic hash of the image itself. The report recomputes that hash on the image it embedded and prints the result. If they don't match, it prints a mismatch in red rather than quietly showing the picture.

**What that proves is narrower than it looks.** The hash proves these bytes are genuinely from this run and haven't been altered. It does **not** prove which step produced them. That's a separate claim, and it needs separate checking — an earlier draft of one of these reports attributed an image to the wrong step while passing every hash check perfectly. The generator now checks the mapping separately and prints a loud error rather than a caption if the two don't line up.

**Most embedded screens are context, not verification evidence.** Applitools captures a "before" and "after" view around each action step. Those show what the screen looked like; no comparison against a baseline was performed on them. They're useful context for a reviewer and they are **not** evidence that a verification occurred. Screens from visual checkpoints — where an actual baseline comparison happened — are the ones that constitute verification evidence, and the report captions them differently. If a caption doesn't say a comparison was performed, none was.

Where a single row collects more screens than fit on the page, the extras aren't dropped: every screen is still accounted for. In the default (protocol) format, Deviations counts the screens not embedded, each embedded screen prints its full hash and verdict beside it, and each step number links to Applitools. In the full format (`--format full`) every screen also gets a row in the Screen index at the back of the report with its hash and its verdict.

## Locking and integrity

The PDF is issued with AES-256 encryption. There's no password to open it, so anyone can read it, but modification, annotation, form filling and page assembly are all denied. Printing and text selection stay on, since an auditor needs both.

One thing worth being precise about, because it's the sort of detail that decides whether a control is real. Those denied permissions are held in place by an *owner password*, and anyone holding that password can open the file with full rights and switch modification back on. So the generator no longer has a fixed one. By default it makes a random owner password for each build and throws it away when the build finishes — which means nobody holds the password to a report I've issued you, me included. If a report needs reissuing, it gets rebuilt from the source data.

The limit of that control, stated plainly: the lock is what a PDF reader honours, not what makes a change impossible. Because the file opens without a password, PDF tools exist that write an unrestricted copy of it without the owner password (we checked: one such tool produced an editable copy of an issued record). So the lock stops accidental and casual edits. What detects a changed copy is the PDF's SHA-256, described next: an altered or unlocked copy no longer matches the `.sha256` filed with the original.

I'd rather tell you this than let you infer it: earlier builds of this tool used a single fixed owner password that lived in the source code. Anyone with access to that code could have unlocked those files, and the automated lock check wouldn't have noticed, because the file still *reports* its permissions as denied. Nothing built that way has been sent to you — this was found and fixed before any report was issued — but you should know the control was strengthened rather than assume it was always this strong.

Two checksums, and I need to correct something the first version of this document implied about them, because it matters for how you file these:

- **A SHA-256 of the source data**, printed on the last page of the report. This is a hash of the run and evidence data the report was generated from. It's **reproducible**: anyone holding the same source data computes the same value, today or in five years.

- **A SHA-256 of the PDF itself**, published in a separate `.sha256` file next to it. This attests to *that exact issued file*.

The correction: those two are not symmetric, and the earlier wording ("recomputing either one detects a change") blurred them. **Regenerating the report from identical source data produces a different PDF hash every time.** We verified this by building the same report twice — two different PDF hashes, the same source-data hash both times. There are two reasons, both unavoidable: the PDF format records a creation timestamp, and the AES encryption generates a fresh key on each run.

What that means in practice:

- The **PDF hash** tells you whether the specific file you filed has been altered since issue. That's a real and useful control.
- It does **not** let anyone re-derive that PDF from the source data and get a matching hash. A mismatch after a rebuild means "this was rebuilt", not "this was tampered with".
- The **source-data hash** is the one that proves the record was built from unaltered inputs.

So file both together, and treat the PDF hash as a seal on the issued document rather than as something a third party reproduces independently. If your procedure needs an independently reproducible check, the source-data hash is the one to write into it.

## What's still open

Being straight about the gaps:

1. **Product version** needs to come from the test. Small change, not done yet. Browser version is now populated, with the dependency caveat above.
2. **Requirement IDs per step.** The report carries a requirement column when the protocol definition is supplied with the run. Autonomous has no native requirement field — I checked this again and there's no custom-property field on their side either — so the mapping lives in your protocol definition and in the test naming, not in the tool.
3. **Step instrumentation.** See above. Still the right end state, now for the dependency and descriptive-text reasons rather than because status is unobtainable.
4. **An unresolved disposition rule** in your procedure, so it's clear who accepts or rejects a visual difference and what gets recorded.
5. **A format review from you.** I built the layout from your description of the execution report you produce today, one line per verify statement with the result beside it. If a real example has fields or structure I've missed, that's the fastest way to close the gap.

## One quirk worth knowing about

If your tests share a login or setup flow, that flow may contain a step that gets skipped at run time (a navigation that's already happened, for instance). It'll show up as a skipped step inside the flow's range in every record built on that flow. It's harmless, but it'll appear every time, so better to know what it is now than to wonder later.

Barry
