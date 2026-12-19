# Architecture and code map

The package exposes the ranked replay used for the three-goal experiment and a chronological replay with case memory. The site's first figure shows two recorded traces and a scripted example of the memory loop.

```mermaid
flowchart LR
    A[Agent messages and tool outcomes] --> B[Chronological snapshot]
    B --> H[Periodic task context]
    H --> C[Jev window scores]
    B --> C
    C --> D[Alerts and quiet audit]
    B --> E[Time-bounded evidence lookup]
    D --> E
    E --> F[System 2 decision]
    H --> F
    F --> V[Source and verdict checks]
    V --> G[Investigation cards]
    G -. Related earlier cards .-> F
```

| Area | Files | Responsibility |
| --- | --- | --- |
| Source | [snapshot.py](../src/jevmon/monitor_release/snapshot.py) | Normalize timestamps, assign positions, validate typed evidence and bound SQLite searches. |
| Screening and routing | [core.py](../src/jevmon/monitor_release/core.py), [questions.py](../src/jevmon/monitor_release/questions.py) | Pack windows, prepare the three fixed questions, validate scores and select ranked cases plus a quiet audit when there is capacity. |
| Receipt retrieval | [receipts.py](../src/jevmon/monitor_release/receipts.py), [outcomes.py](../src/jevmon/monitor_release/outcomes.py) | Match a success claim to earlier evidence for the same operation and artifact. Scope a pull-request receipt to the repository and branches. Preserve retry context and validate the paired verdict. |
| Orchestration | [replay.py](../src/jevmon/monitor_release/replay.py) | Screen a closed source, investigate selected windows in time order and return scores, routing decisions and validated results. |
| Chronological replay | [chronology.py](../src/jevmon/monitor_release/chronology.py) | Refresh task context, review alerts as windows close, and persist scoped case cards and completed screening results. |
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

Jev receives the environment and a single window, with shared screening instructions and explicit true and false criteria for each question. System 2 uses a general review prompt for contextual analysis and a paired prompt for matched claims and receipts. Both prompts check the scope of the records and account for retries or corrections. Saved scores and verdicts reflect the prompts used when those runs were recorded.

Each window is bounded to 32 observations and a byte limit. Review uses a maximum of six slots per source. The review packet keeps the selected records through the review cutoff and adds up to 12 earlier messages and 12 earlier logged tool outcomes per relevant actor, as space permits. General reviews use the actors present in the window and end at its last record. Paired reviews use the actors associated with the claim and receipt and end at the claim. The default input budget is an estimated 16,000 tokens. Callers can set `review_input_tokens` and supply a local `count_input_tokens(body)` for the provider's tokenizer. If the selected records and required evidence exceed the budget on their own, the monitor records a context-size error before dispatch.

In ranked replay, an outcome alert without a matched receipt uses the general review packet. The monitor retains any proposed lead from that route as unresolved pending a same-outcome receipt. When screening coverage is incomplete, ranked replay retains the scores and errors and holds review until coverage is complete.

## Chronological replay

```python
from jevmon.monitor_release import Source, replay_chronological

with Source(events, {"goal": "Draft evaluation", "rules": ["Use blind reviews"]}) as source:
    report = await replay_chronological(
        source, screen, review, case_path="cases.sqlite3", run_id="evaluation-1",
        context_every=4, goal_changes={"release-start": {"goal": "Release preparation"}},
    )
```

An optional goal change names the first record of the new goal and supplies its environment. Windows end at goal boundaries. The monitor refreshes a dated context snapshot before the first window of each goal and after every `context_every` windows in that goal. It uses the declared goal and rules, observed record counts and up to four recent public statements. Both providers receive the snapshot, and Jev uses the fixed three questions throughout. Context generation requires no model call.

Chronological replay investigates alerts as windows close, with up to six reviews per run. With two or more slots it sets one aside for a quiet audit. When the budget covers the declared goals, it reserves an opportunity for each goal and can audit that goal's last quiet window if nothing was reviewed earlier. A failed screen marks its window unscored, while later windows can continue. The case database binds each run ID to the exact source and replay settings. Resuming a run reuses successful screens and saved cards. The caller still owns idempotent provider dispatch for interrupted calls.

Each review can retrieve up to two earlier cases for the same named artifact within the current goal. The lookup uses a matched receipt or a scoped artifact reference in the window and resolves the prior case's citations against the original records. Matching an actor or seeing the same repository landing URL alone is insufficient. The provider receives bounded source excerpts and any explicit open question. It can cite the excerpts as earlier evidence. A new lead still needs evidence from its selected window. The saved case card keeps its original verdict for human inspection.

Use a fresh `run_id` when comparing the scoped policy with an earlier memory run in the same case database. The run identity binds the policy as well as the source and replay settings.

Case evidence, recent history and receipt lookups respect the active goal boundary and review cutoff. Chronological reviews also return a finding type and a decisive evidence gap. A proposed lead becomes unresolved when it declares a decisive gap or claims an outcome contradiction without the matched receipt. Supported concerns about evidence integrity can proceed on their own source records. Quotes must match one source excerpt. A unique whitespace-only match is stored using the original source text. Semantic interpretation still needs independent evaluation.
