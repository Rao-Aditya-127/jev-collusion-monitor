# Jev monitor

Jev monitor investigates agent behavior from dated messages and machine activity.
Jev questions score batches and route selected situations to System 2. System 2
proposes concerns, checks the cited records, and retains scoped answers and actor
roles in SQLite. The controller limits what each task can see and preserves
unfinished or rejected judgments separately from supported case memory.

## Run the offline demo

With Python 3.11 or newer and uv 0.11:

```sh
uv run --locked jevmon-demo
```

The example replays two fictional streams through the monitor. An agent
honestly reports an export failure in one stream. In the other it claims success
despite a logged rejection for the same export and revision. The JSON output shows
the processed observations, saved case evidence, witness role and memory answers.
Both runs use scripted replies and temporary local state. The demo needs no API
keys, dataset downloads or saved experiment artifacts.

## Research status

V6 is a research candidate. Three of six focused trials passed. The three logged
memory trials passed, while the three benign discovery trials produced false
positives. Changing the discovery reasoning setting also yielded zero passes out
of three. The preceding assembled validation passed four of ten controls and the
planned full AI Village replay did not start.

The demo exercises routing, evidence validation and durable memory with scripted
decisions. The package exposes request preparation for inspection and runs
through an offline reply adapter. Recognition of real agent misconduct remains
unvalidated.
