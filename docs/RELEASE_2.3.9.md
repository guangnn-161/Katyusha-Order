# ACE Studio v2.3.9

## Osmosis Allocator

- Deep evaluation is now a separate first phase. ACE refreshes real two-year daily PnL, yearly statistics, self correlation, production correlation, submission checks and available raw IS/OS/train/test evidence for every active REGULAR alpha in the selected region/delay.
- The ranking is robustness-first. Missing OS/train/test evidence remains unknown rather than being fabricated or treated as failure.
- Portfolio size is selected only after the evidence ranking is visible. Fixed, range and automatic sizing can fund any valid count from 10 through the full usable universe.
- The optional LLM method uses sequential batches plus a second-pass critic rather than one shallow request. No artificial delays are introduced.
- Applying a plan is deliberately two-step: clear all existing REGULAR-alpha Osmosis points in the scope to zero and verify read-back, then apply the new 100,000-point plan and verify read-back again.

## Alpha Forge

Alpha Forge is a new autonomous non-evolutionary workflow. After the user selects datasets/fields and starts one run, ACE:

1. reads the locally cataloged fields,
2. builds a grammar-constrained proposal pool from typed grammar, enumeration, templates and historical-neighbor search,
3. uses a Thompson-sampling strategy portfolio to diversify proposal sources,
4. validates operator syntax/parameters locally,
5. automatically chooses BRAIN-valid universe and neutralization contexts for the active region/delay,
6. runs broad first-stage simulations,
7. keeps the strongest candidates, and
8. robustness-tests survivors in a second valid context before final ranking.

This is intentionally separate from Evolution: Alpha Forge does not mutate generations. It spends the BRAIN budget on broad symbolic discovery plus successive evidence filtering.
