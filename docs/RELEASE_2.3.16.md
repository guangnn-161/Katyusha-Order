# ACE Studio v2.3.16

## Osmosis adaptive evidence funnel

Osmosis no longer needs to fetch every expensive evidence class for every alpha in normal use.

- **Fast**: local screen for every eligible alpha, diverse PnL shortlist, local pairwise correlation and portfolio optimization. No forced live self/prod/PowerPool stage.
- **Smart (default)**: local screen for every alpha, adaptive diverse PnL shortlist, block-bootstrap stability, successive elimination, bounded shortlist expansion when the frontier is unstable, and finalist-only live self/prod/PowerPool/submission validation.
- **Full**: exhaustive historical and live evidence for every eligible alpha.

All modes preserve Auto/Fixed/Range funded-count controls, exact 100,000-point allocation, correlation-as-cost semantics, ace_lib point clearing, zero-state verification, and post-apply readback. Smart/fast plan ledgers still contain every eligible alpha; names stopped by the funnel remain auditable at zero points with their evidence tier recorded.

The Osmosis UI persists evidence depth alongside scope/method/size policy and shows LOCAL, PNL, or FULL evidence tiers in the robustness ranking.
