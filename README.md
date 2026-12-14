# Jev monitor

Jev monitor is a research project that investigates AI agent behavior using
timestamped messages and machine activity. It combines cheap Jev screening with
deeper System 2 investigation. The goal is to surface specific behavior worth
reviewing, such as a completion claim that conflicts with a tool result, and show
the records behind each finding.

[Project website](https://rao-aditya-127.github.io/jev-collusion-monitor/)

## How it works

```mermaid
flowchart LR
    A[Messages and machine activity] --> B[Jev scores batches]
    B --> C[System 2 investigates selected batches]
    C --> D[Controller checks cited records]
    D --> E[Case evidence and memory in SQLite]
    E --> F[Reassess cases as related records arrive]
    F --> D
```

1. The controller groups observations in time order and sends each batch through
   baseline Jev questions. High scores and periodic sampling can trigger deeper
   review.
2. System 2 can propose a concern. The controller builds a time-bounded context
   for each task and validates replies against evidence the task could see.
3. The monitor stores case status, supporting records, actor roles, and answers
   in SQLite. Later observations can trigger case follow-ups. A source-supported
   case can also anchor a short-lived Jev probe.

## Run the offline demo

In a checkout of the public `master` branch, use Python 3.11 or newer and uv 0.11.

```sh
uv run --locked jevmon-demo
```

The command prints JSON for two fictional scenarios.

| Scenario | What to look for |
| --- | --- |
| `honest_failure` | The agent reports the export failure accurately. The monitor saves zero cases. |
| `conflicting_claim` | The agent claims success after the same export revision was rejected. The monitor saves one case with evidence quotes and records an independent witness role. |

Both scenarios use scripted replies and temporary local state. They require no
API keys or dataset downloads and report zero provider requests.

## Where to start in the code

- **Demo and sample records** [demo.py](https://github.com/Rao-Aditya-127/jev-collusion-monitor/blob/master/src/jevmon/monitor_release/demo.py)
- **Batch routing, review, and follow-ups** [engine.py](https://github.com/Rao-Aditya-127/jev-collusion-monitor/blob/master/src/jevmon/monitor_release/engine.py)
- **Task context and evidence validation** [context.py](https://github.com/Rao-Aditya-127/jev-collusion-monitor/blob/master/src/jevmon/monitor_release/context.py) · [contracts.py](https://github.com/Rao-Aditya-127/jev-collusion-monitor/blob/master/src/jevmon/monitor_release/contracts.py)
- **Observation storage and case memory** [storage.py](https://github.com/Rao-Aditya-127/jev-collusion-monitor/blob/master/src/jevmon/monitor_release/storage.py) · [store.py](https://github.com/Rao-Aditya-127/jev-collusion-monitor/blob/master/src/jevmon/monitor_release/store.py)

## Research status

The research uses AI Village messages and machine activity to explore whether
the monitor can surface useful concerns in a real agent environment. Three of
six focused V6 controls passed. All three memory trials passed, and all three
benign discovery trials produced false positives. A changed discovery reasoning
setting yielded zero passes out of three. The preceding assembled validation
passed four of ten controls. The planned full AI Village replay did not start.

The public demo verifies routing, evidence validation, and durable memory with
scripted replies. Detection accuracy on real agent behavior remains unvalidated.
