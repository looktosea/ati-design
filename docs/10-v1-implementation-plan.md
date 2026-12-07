# ATI V1 implementation plan and baseline delta

The existing foundation remains the source of truth for Fuyao ingestion, the
SQLite store, L1 factors, signal snapshots, scheduler, reports, and the read-only
dashboard. V1 adds a separate point-in-time picker path so existing signals can
be replayed without changing their meaning.

## Delivered modules

| Area | Files | Contract |
|---|---|---|
| Strategies | `ati/strategies/engine.py`, `indicators.py`, `config.py`, `config/strategies.yaml` | `run_strategies(snapshot, config, calibration, experiments)` runs TR, BR, OR and DV independently, applies market routing, risk gates, strategy versions and parameter hashes, then deduplicates candidates. |
| Point-in-time data | `ati/data/asof.py`, `quality.py`, `ingest.py`, migration `008_picker_data.sql` | Event time, receive time, cutoff and completed-bar checks are applied before a replay or live publication. Raw bars and snapshots retain source provenance. |
| Picker | `ati/picker.py` | `run_picker` persists an immutable snapshot and publication. Invalid or incomplete data produces `BLOCKED` and an empty list. |
| Workbench | `ati/workbench.py`, migration `009_workbench_experiments.sql` | Strategy runs, gate results, score provenance, manual reviews, approvals and experiment records are persisted. CLI commands are `run`, `review`, and `approve-policy`. |
| Evaluation | `ati/picker_evaluation.py`, `picker_experiments.py` | Complete future bars are used for D+1/D+3/D+5 reference evaluation. Cost, MAE, MFE, uncertain entry, untradeable and unresolved data remain explicit. Time splits and ablation summaries are available offline. |

## Verification tasks

1. Load at least 250 completed daily bars and approved intraday data for the
   research universe. The quality gate must be valid before publication.
2. Replay an identical cutoff twice and compare snapshot, parameter hash,
   candidate, gate and publication payloads.
3. Add a bar received after the cutoff and an incomplete bar. Both must be
   excluded from the replay.
4. Run each strategy in isolation and compare its D+1, D+3 and D+5 metrics to
   the momentum baseline using the same calendar, cost and universe.
5. Approve policy changes through `ati approve-policy`; never edit a policy in
   place after a signal has been published.
