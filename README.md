# agy-delegate

A Claude Code plugin that lets Claude hand whole tasks to Google's `agy` CLI (Antigravity), so they run on a Google AI Pro quota. Claude writes a brief, `agy` does the work in a separate copy of the project, and Claude reviews the result before anything reaches the real folder.

## Prerequisites

- `agy` installed and signed in once interactively. Check with `agy models`.
- In Antigravity's settings, AI Credit Overages set to **Never**, so an empty quota never spends purchased credits.
- Python 3.9 or later and `git`.

## Install

In Claude Code:

```
/plugin marketplace add dohyuny7/agy-delegate
/plugin install agy-delegate@agy-delegate
```

## How it works

1. Claude decides a task is worth delegating and writes a brief.
2. `delegate.py run` snapshots the project as it stands, uncommitted work included, into `~/.agy-delegate/work/<id>/repo`. Git-ignored files are left out. The copy has no git remotes.
3. `agy` runs there with a 15-minute limit. At the limit it reports a status and an ETA and can be resumed.
4. For a write task, the changes come back as a patch. Claude reviews it, then `delegate.py land` applies it to the real folder as uncommitted changes.

The routing rules, the brief template and the review rules are in [skills/agy-delegate/SKILL.md](skills/agy-delegate/SKILL.md).

## Per-project files

Both are optional and go in the project root.

- `.agy-deny`: this project is never delegated. Use it for NDA or employer work.
- `.agy-rules.md`: rules added to every brief for this project, for example "never run `scripts/run_hf.py`".

## Log

`~/.agy-delegate/log.tsv` has one line per run, resume and close: the mode, model, result, minutes, and Gemini quota before and after. Use it to see how often delegated work is accepted, fixed or taken over.

## Limits

- **`agy` is not confined to its copy.** It can read and write other folders by absolute path, and its `--sandbox` flag does not stop that. The copy, the standing rules and the missing remotes make an accident unlikely, not impossible. Keep your own backup of anything expensive to recreate.
- **Whatever `agy` reads is sent to Google.** Check Antigravity's data-use settings for your plan.
- Write tasks need a git repo. Folders over 200 MB that are not git repos are refused.
- Tested on macOS only.

## Tests

```bash
python3 -m unittest tests.test_delegate
```

The tests use a fake `agy` and spend no quota.
