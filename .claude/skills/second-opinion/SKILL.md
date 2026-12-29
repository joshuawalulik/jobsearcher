---
name: second-opinion
description: Read the top undecided matches against the resume bank and save a written fit verdict (apply, apply with caveats, skip) beside each score. Use when the user asks for a second opinion on matches, asks which jobs are really worth applying to, asks to triage or review the feed, or names a job to judge.
---

# Second opinion

The score ranks the feed from titles and keywords. It can't tell a
must-have from a nice-to-have, read a domain requirement, or notice that a
posting is a team-lead role. This skill reads the full posting the way the
application workflow's Stage 2 screen does and writes the judgment down
beside the score.

Hard rules:

- The verdict is advice. It never changes a score, a gate or the feed's
  order, and nothing here tracks, dismisses or applies. Those stay the
  user's calls.
- The score breakdown is evidence, not a verdict. Say where it's misleading.
- Every claim about the user comes from the master bank. If the bank
  doesn't show it, it's a gap, not a guess.
- Follow the standing rules in CLAUDE.md and memory about companies the
  user won't apply to or contact. A posting from one of them is a skip,
  with that rule as the reason.

## 1. Pick the jobs

- A job the user names: use its job id (search the feed by title or company
  if they gave a name).
- Otherwise: `python -m fit_notes list [N]`. It lists the best undecided
  matches with no opinion yet, above `second_opinion.min_score`, and N
  defaults to `second_opinion.batch_size` in profile.yaml.
  Jobs on the latest sweep's recommendation list come first, marked
  `(recommended)`: those are the ones the user is about to be asked to
  stage, so judge them before anything else.
- After a sweep, or when asked to judge the recommendations:
  `python -m fit_notes list --recommended` lists only those. When it says
  nothing is waiting, stop: the list is already judged.

## 2. Read what you judge against

Once per run, read `<workflow.home>/claude/Resume_Master_Bank.md`
(`workflow.home` is in config/profile.yaml). It holds what the user can
truthfully claim, the standing rules, and the known gaps.

Take the rest from memory and CLAUDE.md rather than from this file, since
they change: years of paid experience, the stack order, which languages
are paid and which are personal-project only, the locations, the pay floor
and target, and the kinds of role the user has ruled out.

## 3. Read each posting

`python -m fit_notes show JOB_ID` prints the link, the score reasons and
the full description. Read the whole description. Then check, in this order:

1. **Eligibility:** graduation windows, clearance, location or relocation
   lines, sponsorship wording, application caps.
2. **Level:** the years line, and the duties. Leading a team, owning a
   roadmap or global production support outweigh a mid-level title.
3. **Must-haves:** list what the posting requires (its requirements
   section, not the wish list). Mark each met, met by a personal project
   only, or missing.
4. **Domain:** a domain named among the requirements (fund accounting,
   trade lifecycle, ad tech, clinical) is a must-have.
5. **What the wish list offers:** matches there are tie-breakers, not reasons.
6. **Pay**, when stated, against the floor and target.

For many jobs, read them in parallel with subagents (one job each, read
only), giving each the same checklist and the bank path, then write the
notes yourself.

## 4. Decide

- **apply:** level fits, every must-have is met or nearly so.
- **caveats:** worth an application with one or two real gaps the user
  should go in knowing. Name them.
- **skip:** a must-have, the level or the domain is out of reach, or it
  breaks a standing rule.

When two postings at one company compete, say which one to send.

## 5. Save it

Pass the note on stdin:

    python -m fit_notes save JOB_ID VERDICT < note.txt

VERDICT is `apply`, `caveats` or `skip`. Write the note to a file in the
scratchpad first, or pipe it in.

The note is what the user reads in the report, so write it for them:

- First line: the verdict in a sentence, with the deciding reason.
- Then short lines: what fits, what's missing, level and pay, and where the
  score misleads if it does.
- Quote the posting for anything surprising. Under about 120 words.
- No em dashes, no hype.

Each save re-screens the latest recommendation list and prints its new
count: a `skip` takes the job off the list and the next one moves up, so
after saving, run `python -m fit_notes list --recommended` again and
judge any job that moved onto the list, until nothing is waiting.

Saving again replaces the earlier opinion, so re-judge a job when its
description changes or the user disputes the call.

## 6. Report

A short table, best first: score, company and role, verdict, the one-line
reason. Then say which ones you'd apply to first. Ask before tracking or
dismissing anything.
