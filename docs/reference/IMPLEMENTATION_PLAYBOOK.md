# Implementation Playbook

> **Owner:** Engineering Delivery
> **Status:** Active — v1.1
> **Last Review:** 2026-11-29
> **Decision Authority:** Engineering Leadership; Risk Owner for live gates
> **Depends On:** [GOVERNANCE.md](GOVERNANCE.md), [TESTING_STANDARD.md](TESTING_STANDARD.md), [RISK_POLICY.md](RISK_POLICY.md)
> **Supersedes:** v1.0
> **Review Frequency:** Quarterly; after a material release incident

## Delivery lifecycle

```mermaid
flowchart LR
  Q[Research question] --> E[Evidence record]
  E --> D[Design + ADR/RFC]
  D --> T[Implement + tests]
  T --> B[Benchmark / replay]
  B --> P[Paper trading]
  P --> A[Human approval]
  A --> L[Restricted live]
  L --> M[Monitor + reconcile]
  M --> R[Reflect / improve / retire]
  R --> Q
```

## Phase gates

| Gate | Entry evidence | Exit evidence |
|---|---|---|
| Research | falsifiable question and source inventory | reproducible, graded evidence record |
| Design | clear boundary, alternatives, failure analysis | approved RFC/ADR and acceptance tests |
| Build | versioned contract and test plan | reviewed implementation; unit/integration tests pass |
| Validate | deterministic build artifact | replay, simulation, walk-forward/Monte Carlo, benchmark results |
| Paper | approved strategy package and limits | broker/session behavior, reconciliation, operational readiness |
| Restricted live | accountable human approval, rollback, on-call | bounded performance and zero unresolved critical control failures |
| Scale/retire | sustained evidence | explicit allocation change or retirement ADR |

## Required practice

Start every change by identifying its owner, affected state, authority boundary, sources of truth, failure modes, observability, and reversal. Develop in small increments. Test negative as well as successful paths. Compare performance-sensitive work to baseline. Keep immutable artifacts for code, configuration, datasets, strategy package, experiment, and deployment.

## Deployment and rollback

Deploy the identical signed/immutable artifact through isolated environments. Verify health, telemetry, risk decisions, broker connectivity, and reconciliation before enabling any strategy. For every release or paper-hardening acceptance run, record:

- The pinned git commit SHA and immutable/signed artifact identifier
- Exact test/runtime environment details
- Dataset and package manifest SHA-256 hashes (e.g., `daily-rebalance.v1.json`, `us_sp50_earnings_pit_v1.json`)
- Deterministic fake-broker end-to-end transcript and reconciliation outcome
- Separate local test/CI check results and remote CI workflow runs (`.github/workflows/ci.yml`) — never claim a remote check that was not executed

**Rollback (Task 6 fail-closed rules):**

1. Set reviewed `execution_enabled` / `--live` automation to `false` (default dry-run).
2. Keep the kill switch latched if triggered (`HALTED`).
3. Preserve `.titan_state.db`, `.titan_india_state.json`, and `.titan_scheduler_state.json` (**never** delete events or reset state to make the dashboard look clean).
4. Revert code, configuration, and artifacts to a known verified commit and manifest digest.
5. Reconcile against broker truth before any authorized two-person re-enablement.

A rollback plan is required before a live-impacting change starts.

## Production monitoring and reflection

Monitor SLOs, event lag, data freshness, risk rejections, broker errors, fill anomalies, reconciliation drift, storage health, and resource saturation. Post-incident and post-release reviews answer what happened, why controls behaved as they did, which evidence changed, and whether an ADR/risk/test/document update is needed. The Reflection loop may create research tasks; it cannot change live strategy or risk policy autonomously.

## Definition of done

A change is done when its tests and required gate evidence are recorded (pinned commit/artifact, environment, dataset and manifest SHA-256 hashes, fake-broker transcript, reconciliation outcome, and separately recorded local vs. remote CI checks), operational monitoring/alerts and rollback are verified, dashboards and runbooks are current, the selected strategy is not in an absorbing negative result, no policy exception remains open, and **Architecture Council plus Risk Owner sign-off** is captured before enabling any live or paper strategy (until signed off, TITAN may produce research/shadow proposals and read-only telemetry only). The staged direction aligns with `../IMPLEMENTATION_ROADMAP.md` but is constrained by the critical changes in `../HOSTILE_REVIEW.md`.
