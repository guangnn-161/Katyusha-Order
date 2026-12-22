# ACE Studio v2.3.18

## AutoPilot context diversification

- Stage 1 assigns candidates across all BRAIN-valid universe/neutralization pairs in a diversity-first balanced schedule.
- No context pair repeats until the valid pair space is exhausted.
- Stage 2 moves every surviving expression to a different context whenever at least two valid pairs exist.
- A one-expression run therefore still receives cross-context validation when BRAIN exposes alternatives.
- Explicit per-expression simulation configurations avoid the Cartesian explosion that would occur if every expression were simulated in every context.
- AutoPilot live sample cards show the assigned universe and neutralization.
- Live telemetry and completed-run summaries report context coverage.
- Existing field/operator diversity, full REGULAR Operator Atlas generation, two-stage robustness ranking, and session safety remain unchanged.
