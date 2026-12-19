# Architecture and code map

The published package implements the simple replay used in the three-goal experiment. Open the site's Method section for two interactive traces from source entry through saved verdict.

```mermaid
flowchart LR
    A[Agent messages and tool outcomes] --> B[Chronological snapshot]
    B --> C[Jev window scores]
    C --> D[Ranked queue and quiet audit]
    B --> E[Time-bounded evidence lookup]
    D --> E
    E --> F[System 2 decision]
    F --> G[Source validation and replay results]
```

| Area | Files | Responsibility |
| --- | --- | --- |
| Source | [snapshot.py](../src/jevmon/monitor_release/snapshot.py) | Normalize timestamps, assign positions, validate typed evidence and bound SQLite searches. |
| Screening and routing | [core.py](../src/jevmon/monitor_release/core.py), [questions.py](../src/jevmon/monitor_release/questions.py) | Pack windows, prepare the three fixed questions, validate scores and select ranked cases plus a quiet audit when there is capacity. |
| Receipt retrieval | [receipts.py](../src/jevmon/monitor_release/receipts.py), [outcomes.py](../src/jevmon/monitor_release/outcomes.py) | Match a success claim to earlier evidence for the same operation and artifact. Scope a pull-request receipt to the repository and branches. Preserve retry context and validate the paired verdict. |
| Orchestration | [replay.py](../src/jevmon/monitor_release/replay.py) | Screen a closed source, investigate selected windows in time order and return scores, routing decisions and validated results. |
| Demo and site | [demo.py](../src/jevmon/monitor_release/demo.py), [index.html](../index.html) | Run a repeatable fictional example or walk through recorded research results. |

## Input and provider contract

Construct a `Source(events, environment)` with an iterable of observations and a JSON-compatible environment object. Each observation has an `id`, `actor`, `kind` of `message` or `activity`, `text` and timezone-aware `available_at`. Supply `evidence_segments` when the adapter can identify action attempts and tool results. Segment offsets are character offsets into `text`. A machine record without typed spans defaults to general recorded activity.

```python
from jevmon.monitor_release import Source, replay

async def investigate(events, environment, screen, review):
    with Source(events, environment) as source:
        return await replay(source, screen, review)
```

The async `screen` and `review` callbacks receive a logical request ID and a provider body. They return a checkpoint containing `{"final": provider_response}` on success or `{"error": reason}` on failure. [ScriptedReplies](../src/jevmon/monitor_release/demo.py) is a working example. Provider transport, paid request budgets and durable checkpoints belong to the caller.

Each window is bounded to 32 observations and a byte limit. Review uses a maximum of six slots per source. An outcome alert without a matched receipt remains unresolved locally. When screening coverage is incomplete the results retain the scores and errors for inspection, and review waits for a complete screen. Quotes are checked against records in the packet. Interpretation and causal claims need a separate evidence check.
