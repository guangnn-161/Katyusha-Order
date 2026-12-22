# ACE Studio v2.3.14

v2.3.14 makes the Osmosis allocation workflow explicit and reliable after deep evaluation.

- The three allocation methods are always visible immediately after analysis: **2Y PnL · Max Combined Sharpe**, **Historical Quality · Year-by-Year**, and **LLM Quality Analyst**.
- Allocation controls now appear **above** the robustness ledger instead of below a tall table, and remain sticky on wide screens while the ranking is reviewed.
- Portfolio-size policy is explicit with **Auto / Fixed / Range** segmented controls. **Auto is the default**; ten remains only the minimum constraint.
- The workflow rail now reflects the real sequence: Deep evaluate → Choose allocation → Review plan → Clear / Apply / Verify.
- Deep-analysis progress and plan-building/LLM progress are labeled separately.
- Job polling terminates cleanly if a job status becomes unavailable instead of spinning indefinitely.
- Frontend fallbacks keep all three method names/descriptions visible even if method metadata is temporarily unavailable from the scope report.
- Existing clear-through-`ace_lib`, zero-state verification, exact 100,000-point validation, and read-back verification remain unchanged.
