---
name: agy-delegate
description: Use before spawning a subagent or starting any large self-contained task (bulk reading or summarising, web research, well-specified coding, boilerplate, scaffolding, tests to a spec). Delegates the whole task to Google's agy CLI on a separate quota and returns a short result and a patch to review.
---

# agy-delegate

Hand whole tasks to Google's `agy` CLI so they run on the user's Google quota, not their Claude quota. You stay the planner and the reviewer.

## When this applies

- Main session only. If you are a subagent, do not delegate.
- Delegate by default, without asking, when the task is self-contained, can be fully described in a brief, and is large: roughly, work you would otherwise hand to a subagent.
- Tell the user in one line each time: "Delegating the case-selection script to Gemini 4 Neon."
- Delegate whole tasks only. Never use `agy` to answer a single question.
- Small tasks stay with you. Each delegation costs you a brief, a review and one or more wake-ups, and costs `agy` about 10,000 tokens before it starts.

## Routing

| Task | Mode | Model |
|---|---|---|
| Reading or summarising a large codebase or long documents | `read` | `gemini-4-hydrogen-medium` |
| Web research, fact lookup | `research` | `gemini-4-hydrogen-medium` |
| Interpreting existing charts or screenshots; analysis over very long inputs | `read` | `gemini-4-neon-medium` |
| Well-specified coding, boilerplate, scaffolding, tests to a clear spec | `write` | `gemini-4-neon-medium` |
| Reviewing a large diff from a delegation (see Review) | `read --reuse` | `gemini-4-carbon-medium` |

Keep on Claude (you, or a Sonnet subagent):

- driving a browser or UI
- code migrations
- debugging that depends on this session's context
- anything needing Claude skills or connectors
- anything touching secrets or credentials
- a write task in a folder that is not a git repo

When `gemini_quota_left` from the last result is under 30, use Hydrogen where you would have used Neon.

## Writing the brief

Write a brief file (in your scratch folder, not the project) with:

- **Goal.**
- **Files or area.** These also become your `--allow` globs.
- **Decisions already made, and files to read first.** `agy` has none of this conversation.
- **Constraints.**
- **Setup command**, if the check needs dependencies. The copy has no installed dependencies.
- **Acceptance command.**
- **Data.** Git-ignored files are not in the copy. Either pass `--include <path>` for a small sample, or put the real schema and a few sample rows in the brief.

Never put credentials or the user's personal details in a brief.

**Result-critical tasks.** If the output feeds results the user relies on (a sampler, a unit conversion, a metric), write the key test assertions in the brief yourself. Otherwise `agy` can write tests that agree with its own bug.

The wrapper appends the project's `.agy-rules.md` and a set of standing rules to every brief, so do not repeat them.

## Commands

`delegate.py` is in this skill's base directory. Run it with `python3` from inside the project. Start `run` and `resume` as background commands: they can outlast the 10-minute foreground limit. Each prints one JSON object.

```
python3 <base>/delegate.py run --mode read|write|research --model <slug> --brief <file>
        [--timeout <minutes, default 15>] [--allow <glob>]... [--include <path>]... [--reuse <id>]
python3 <base>/delegate.py resume --id <id> --timeout <minutes> [--message "<fix request>"]
python3 <base>/delegate.py land --id <id>
python3 <base>/delegate.py close --id <id> --outcome accepted|fixed|taken-over
```

`agy` never works in the real project. It works in a copy under `~/.agy-delegate/work/<id>/repo`, taken from the folder as it stands, uncommitted work included. In `write` mode its changes come back as a patch that only `land` applies.

## Reading the result

- `state: done`: the task finished. `response` is the first 4,000 characters; the full text is at `response_file`.
  For `read` and `research` tasks, run `close --outcome accepted` once you have what you need; it deletes the copy.
- `state: checkin`: the time limit was reached. See Check-ins.
- `state: failed`: do the task yourself and tell the user in one line. No retry. If the result has an `id`, run `close --outcome taken-over`.

Reasons you can act on:

| `reason` | Meaning |
|---|---|
| `quota` | Gemini quota is under 5%. Do not delegate until it resets. |
| `denied-project` | The project has a `.agy-deny` file. Never delegate here. |
| `not-git` | Write tasks need a git repo. |
| `too-large` | The folder or the includes exceed 200 MB. |
| `secret-include`, `bad-include` | Fix the `--include` paths. |
| `denied`, `empty-response` | `agy` was refused a tool it needed. |
| `agy-error` mentioning the model | Run `agy models` and use the nearest listed slug next time. |
| `conflict` (from `land`) | The patch no longer applies. Nothing was changed. Resolve by hand from `patch.diff` in the work folder, or tell the user. |

Write mode adds `diff_stat` and `out_of_scope` (changed files matching none of your `--allow` globs).

If `leftovers` is non-empty, tell the user once that old delegations were never closed, and close them.

## Check-ins

1. The first run has a 15-minute limit.
2. On `checkin`, tell the user the status in one line, read the ETA from `response`, and `resume` with that many minutes, capped at 30.
3. On a second `checkin`, do the same once more.
4. If it is still unfinished after the second resume, take the task over from the partial work.

## Review (write mode)

You are the final check. Do not reject acceptable work and redo it.

1. **Pass rule.** Read `diff_stat`, read the diffs of risky files in `patch.diff` (next to `response_file`), and run the acceptance command in the copy yourself. If it passes and `out_of_scope` is empty, accept. Style, or "I would have done it differently", is not a reason to reject.
2. **Out-of-scope files:** read each in full. A changed existing test is a defect unless the brief asked for it.
3. **Result-critical tasks:** read the whole diff, whatever its size.
4. **Small defects:** if the fix is a few lines, accept, `land`, and make the fix yourself in the real project.
5. **Real defects:** send a specific fix request with `resume --message`. At most two fix rounds.
6. **Take over** only after two failed fix rounds, starting from the partial work.
7. **Large diffs** (over about 300 lines, not result-critical): first run `run --mode read --reuse <id> --model gemini-4-carbon-medium` with a brief asking for a short defect list against the original brief. Then read that list and the flagged files only.

To accept: `land`, rerun the acceptance command in the real project, then `close --outcome accepted` (or `fixed` if it needed a fix round). The landed changes are uncommitted; commit only if the user asks.

To take over: `land` the partial patch if it is useful, then `close --outcome taken-over`.

## Limits to keep in mind

- `agy` is not confined to its copy. It can reach other folders by absolute path. Never put the real project's path in a brief.
- Whatever `agy` reads is sent to Google.
- A check-in kills whatever command `agy` was running at that moment.
