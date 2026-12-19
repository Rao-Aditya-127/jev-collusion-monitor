# Working on Jev Monitor

Start with [README.md](README.md), then use [the architecture map](agents/architecture.md) to find the code for your task. Read [the research status](agents/research-status.md) before changing the review rules or describing the experiment results.

## Verify a change

- Run `uv run --locked --no-dev jevmon-demo`. The three fictional cases exercise ordinary work, a source-backed lead and a quiet audit with retry evidence.
- Open `index.html` locally for site changes. Check the architecture explorer and the Results case tabs. The page is self-contained.
- Run `git diff --check` and review the staged paths before publishing.

## Work within the published scope

The public monitor lives in `src/jevmon/monitor_release/`. Keep source timestamps, stable record IDs and the distinction between an agent’s statement and a tool receipt. Treat case verdicts as review outputs and document separate evidence checks.

The demo uses fictional observations and scripted provider replies. For live experiments, use your own authorized inputs and keep provider keys in the local environment. Keep raw dataset exports, research notes, run ledgers, the local dashboard and experiment artifacts out of the public commit. Put stable collaboration notes in `agents/`.
