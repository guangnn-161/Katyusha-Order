# ACE Studio 2.4.7 - Staged simulation, stop keeps results, new Results view

## Staged simulation (new)

The Simulation panel has a **Manual / Staged (auto)** switch.

- **Stage 1 - screen:** each expression runs once, on the selected universe and neutralization with the
  best track record in your own results for this region and delay (smoothed so thin history is not over-trusted).
- **Stage 2 - broaden:** only promising expressions (passed, or |Sharpe| at or above the bar, or good fitness)
  are tried in the next-best configurations; strongly negative ones are tested negated.
- A budget caps the total; **Preview plan** shows the chosen configuration and the saving versus Manual
  (for example 100 expressions x 12 configurations: about 250-350 simulations instead of 1,200).
- Every result is stored as usual, so the next run's choices improve - research compounds.

## Stopping keeps results

Stop no longer throws away work. No new batches are submitted, but simulations already running on BRAIN
(which BRAIN finishes and charges anyway) are polled to completion and their results are saved. Polling is
abandoned only if they outlive a grace period.

## Results

- The Simulation results panel lists the strongest results first by absolute Sharpe. Strong negatives are
  marked **invert** with a one-click **Test -** that simulates the negated expression.
- Results & Analytics: clickable summary cards (simulated, pass rate, invert leads, near pass, best |Sharpe|,
  holdout pairs), a Sharpe distribution chart, filter and region chips, signed Sharpe bars, "strongest first"
  sorting by default, and **One row per expression** to see each expression's best configuration.

## Updates

- The updater now checks a public, binaries-only release feed first (no access token needed) and falls back
  to the private feed with the install's token. Every build is still verified against the pinned signature.

A normal signed update, signed with the original maintainer key. The public Windows build excludes Osmosis.
