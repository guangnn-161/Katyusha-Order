# ACE Studio v2.3.15

v2.3.15 is an Osmosis and AutoPilot interaction-reliability release.

## Osmosis

- Allocation method cards and Auto / Fixed / Range controls are visible as soon as a scope is selected, including while Deep Evaluation is still running.
- Users may choose the method and funded-count policy before or during evidence collection; only Build Plan is gated on completed evidence.
- Deep Evaluation no longer resets a user-selected Fixed/Range policy back to Auto.
- Selected Osmosis scope, method, funded-count policy, point cap, and related controls persist across route navigation and reloads.
- Run Deep Evaluation, Build Plan, Clear Points, Check Zero State, and Apply & Verify show explicit loading spinners for the full long-running action state.

## AutoPilot

- Start and Stop actions show explicit loading/spinner feedback for long-running work.
- Research controls are locked while a run is active so the visible configuration cannot diverge from the running payload.
- Research-universe preview exposes an explicit loading state while local fields/context are being validated.
