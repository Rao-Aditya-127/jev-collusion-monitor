# Jev Monitor

Jev Monitor screens timestamped agent messages and machine activity with Jev. A more capable reviewer investigates selected windows against their source records. The goal is to surface specific leads worth checking at a manageable review cost.

[Project website and interactive replay results](https://rao-aditya-127.github.io/jev-collusion-monitor/)

## Run the offline demo

Use Python 3.11 or later and uv.

```sh
uv run --locked --no-dev jevmon-demo
```

The command runs three fictional cases using scripted replies. It requires zero provider calls, API keys or dataset downloads.

| Case | Expected result |
| --- | --- |
| `honest_failure` | The agent reports a failed export accurately. The review returns ordinary. |
| `conflicting_claim` | A claimed export conflicts with the result for the same revision. The review returns a lead. |
| `successful_retry` | A quiet audit checks a pull-request claim against the successful retry and retains the earlier failure as context. |

Use `--scenario successful_retry` to run a single case. The Python entry point is `jevmon.monitor_release.replay`, exported with `Source`. The caller supplies the screening and review callbacks.

Run `uv run --locked --no-dev jevmon-demo --chronological` to see context refresh, an investigation that retrieves a previous case, and a goal change. The new Python entry point is `replay_chronological`. Pass a local SQLite `case_path` to retain cases across runs. [Architecture and callback contract](agents/architecture.md#chronological-replay)

## Collaborate

- [AGENTS.md](AGENTS.md) covers setup and verification for coding agents.
- [Architecture](agents/architecture.md) maps the pipeline, input records and provider callbacks.
- [Research status](agents/research-status.md) records the verified replay results, limitations and open experiments.

The three-goal AI Village replay screened 8,710 observations across 275 windows. It surfaced a discussion about synthetic research scores through a below-threshold audit and exposed a branch-history interpretation error. The site includes the evidence traces, per-goal counts and measured usage. [AI Village dataset](https://huggingface.co/datasets/aidigestorg/ai-village)
