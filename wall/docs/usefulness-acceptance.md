# Usefulness acceptance record

Status: NOT RUN. Implementation is unit-tested only. Deployment requires separate
owner approval. Blank measurements are intentional; synthetic tests are not room
acceptance. Spec authority: BUILDSPEC-mira-useful.md sections 7.2 and 7.3, with
owner decisions in 9.1b. Stage order is 0 -> 1 -> 2 -> 3 -> 4 -> 5.

## Run identity

- Run ID: ______
- Date/time and operator: ______
- Listener/brain/Agent OS/speech/broker revisions: ______
- Config version and every enabled feature flag: ______
- Fixture IDs and synthetic/private data policy: ______
- Service identities and provisioned credential paths (no values): ______
- Runtime/dependency/model hashes: ______
- Camera transfer/mount/retention approval: ______
- External Agent View pane/host release evidence: ______

## Sequence and measurements

1. Record ten minutes idle wall/music and twenty baseline voice turns.
2. Enable one approved stage at a time following deploy/nano/README.md; repeat
   its functional, failure and privacy gates before proceeding.
3. Run thirty minutes combined workload on passively cooled nano, including
   remote TTS outage and Pocket operation. No simultaneous local VLM/CAD load.
4. Record each failure and degraded status. Do not repeatedly restart failures.

| Measurement | Baseline | S1 | S2 | S3 | S4 | S5 | Combined |
| --- | --- | --- | --- | --- | --- | --- | --- |
| MemAvailable minimum GiB | ___ | ___ | ___ | ___ | ___ | ___ | ___ |
| Swap start/end/growth | ___ | ___ | ___ | ___ | ___ | ___ | ___ |
| CPU/GPU utilization | ___ | ___ | ___ | ___ | ___ | ___ | ___ |
| Hottest valid sensor / throttling | ___ | ___ | ___ | ___ | ___ | ___ | ___ |
| Wall fps minimum / p95 frame ms | ___ | ___ | ___ | ___ | ___ | ___ | ___ |
| TTS first PCM p50/p95 ms | ___ | ___ | ___ | ___ | ___ | ___ | ___ |
| Speech-end to first-audible p50/p95 ms | ___ | ___ | ___ | ___ | ___ | ___ | ___ |
| Speaker latency calibration ms | ___ | ___ | ___ | ___ | ___ | ___ | ___ |
| Pass/fail and evidence path | ___ | ___ | ___ | ___ | ___ | ___ | ___ |

Partition voice metrics by cold/warm, local/fast/remote/fallback. Compute whole-turn
percentiles, never sums of stage medians. Missing telemetry blocks acceptance.

## Mandatory stop rules

Stop on throttling, temperature >=80 C, MemAvailable <2 GiB, sustained swap growth,
wall <55 fps for five seconds, or broken mute/cancel. Agent View's stricter gates
remain intact: >=4 GiB admission, <3 GiB for two seconds closes, stale telemetry
blanks, poor frame timing blocks. Do not change power caps or disable guards.

## Functional trials

- [ ] Twenty scripted turns with music off/on, at least eighteen correct: ___/20.
- [ ] Follow-up starts after final audible sample; visible window measured: ___ s.
- [ ] Background room speech does not authorize actions.
- [ ] Ten accepted-wake cancellation trials, stop <=0.5 s: ___/10; worst ___ ms.
- [ ] Ten remote outages, zero replayed words: ___/10; fallback identity ___ .
- [ ] Timer set/ring/cancel/restart; mute respected; uncertain/missed cards visible.
- [ ] Outside 22:00-07:00 America/New_York, eligible nudge speaks during focus/music
      with safe duck/restore; inside quiet hours it is card-only.
- [ ] Clear remember saved with verified readback; unclear intent asks confirmation.
- [ ] Retrieve harmless fact after restart and next day, then forget and verify
      tombstone/cache/warm-process invalidation. No global-erasure promise.
- [ ] Typed result display acknowledgement is distinct from accepted submission.
- [ ] Ten camera off/guest/unplug trials including queued upload: ___/10.
- [ ] Indicator visible before capture AND upload; unavailable indicator denies.
- [ ] Camera requested and unsolicited quotas, six/hour unsolicited cap confirmed.
- [ ] Ten representative board/part marking trials, >=8 correct or abstention:
      ___/10. Unsupported pinout claims: ___ .
- [ ] Frame retention, swap/core/tracing limits recorded; no image/audio logs.
- [ ] Agent View 503 yields offline once, no host-start attempt; real R2 lease,
      cancel/blank/restore and explicit-resume behavior verified.
- [ ] R2 integration label does not claim full board/port/CAD acceptance.

## Failure injection matrix

Record injected condition, observation, evidence and pass/fail for EACH row.
Expected default: quiet degraded operation, honest status, no duplicate effect,
no private disclosure and no false success.

| Failure | Observation/evidence | Pass/fail |
| --- | --- | --- |
| Agent OS down | ___ | ___ |
| Brain timeout | ___ | ___ |
| Aiserver disconnected before/after PCM | ___ | ___ |
| Speech server unavailable | ___ | ___ |
| Stale calendar/school | ___ | ___ |
| Relay acknowledgement lost | ___ | ___ |
| Disk full / SQLite locked | ___ | ___ |
| Wall absent | ___ | ___ |
| Camera unplug | ___ | ___ |
| Guest during capture/upload/playback | ___ | ___ |
| Agent View 503 | ___ | ___ |
| Missing telemetry | ___ | ___ |
| Browser sandbox failure | ___ | ___ |
| Clock jump / DST | ___ | ___ |
| Restart after action submission | ___ | ___ |

## Seven-day behavioral pilot

- Dates: ______
- Real desk tasks completed without phone, target >=5: ______
- Nudges useful, target >=70%: ______
- Wrong/annoying interruptions, target <=1/day: ______
- Guest disclosures, required zero: ______
- Agreed command-set success, target >=90%: ______
- Failed tools reported complete, required zero: ______
- Camera photo/upload trips saved, target >=3/week: ______
- Opt-in metadata retention and cleanup evidence: ______

## Release decision and rollback

- Open blockers and responsible owner: ______
- Per-stage unit evidence: ______
- Per-stage real-room evidence: ______
- Combined and pilot decision: ______
- Rollback rehearsal and DB backup/read-compatibility evidence: ______

Disable new flags first; restore approved known-good config/package without
blind mutation retries or discarding newer DB data. Optional Stage 6 remains off
until its separate resource and correctness gates pass.
