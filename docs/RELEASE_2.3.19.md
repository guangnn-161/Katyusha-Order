# ACE Studio v2.3.19

## AutoPilot operator-contract hardening

- AutoPilot now performs an independent required-argument/arity validation pass before any candidate reaches simulation.
- The validator no longer relies solely on the same local Operator Atlas signature used by generation, preventing stale/partial metadata from validating malformed expressions.
- Conservative bundled REGULAR signatures provide a minimum arity floor when a locally synchronized operator row incorrectly contains no required parameters.
- Operator-Atlas proposal generation repairs incomplete local contracts before constructing calls.
- Invalid expressions such as `greater_equal()` are rejected before BRAIN submission.
- AutoPilot neutralization `NONE` is hard-excluded. If `NONE` is the only neutralization BRAIN exposes for a region/delay, AutoPilot refuses that context rather than silently using it.
- Existing per-candidate universe/neutralization diversification remains active across all remaining valid neutralizations.
