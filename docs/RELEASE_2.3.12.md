# ACE Studio v2.3.12

AutoPilot live-workbench release.

## AutoPilot

- Fixed the live progress contract: AutoPilot no longer remains visually stuck on `planning` while BRAIN simulations are active.
- Added a stable nested live progress view containing high-level AutoPilot stage plus the lower-level simulation engine phase.
- Added live generated-candidate samples before a run completes, including proposal source, field count, operator count, and Stage-1 scores when available.
- Added explicit four-stage workflow: Prepare, Screen, Validate, Rank.
- Redesigned configuration controls as sharp segmented/preset buttons for field mode, candidate budget, operator ceiling, and BRAIN concurrency.
- Added live proposal/validation/survivor/worker/queue/completion telemetry and a visible progress bar.
- Stage 1 and Stage 2 status remain stable while the shared simulation engine moves through submit, poll, and stats phases.
- AutoPilot jobs now participate in the BRAIN-session reserve guard because they perform live simulation work.

## Compatibility

The public workspace remains `/autopilot`; the existing `/api/forge` API and `forge:*` persistent settings keys remain compatible.
