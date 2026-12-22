# ACE Studio 2.4.2 — Operator diversity and data-aware AutoPilot

## Alpha Lab: every operator family, no repeats

Large runs could use only a handful of operators. Two local proposal sources were built from a
fixed set of about eight operators (rank, zscore, ts_delta, ts_mean, ts_rank…), and the LLM was asked
for hundreds of expressions in a single call, so it fell back on the same familiar operators.

- A new operator plan assigns each candidate a field and a core operator. Every operator family
  (time-series, cross-sectional, group, arithmetic, logical/conditional, vector) is visited, and no
  operator repeats until every operator suited to that field has been used. The order is fresh each run.
- The LLM now works in batches of 20, up to 4 at a time. Each batch carries its slice of the plan and the
  ideas already produced, so it cannot keep restating the same idea.
- The same idea with different numbers (identical structure and fields) is kept once. Ideas from earlier
  runs are used only after new ones run out.
- The final selection gives every core operator a turn before any gets a second.
- In a 2,000-candidate local pool, distinct operators rose from 7–8 to about 120.
- Fixed: the economic-sense review's minimum score was never applied, because of a missing import.

## AutoPilot: random, but data-aware

Operators are matched to what each field holds and where it comes from:

- **Data nature:** continuous values, ratios, counts, sparse events or flags, vectors. Sparse event
  fields get event operators (decay, days since change, hump, backfill, conditional gating), never
  ts_zscore/ts_rank as if they were continuous.
- **Data family:** analyst, fundamental, price-volume, news/sentiment, options, model/risk. Each family
  has preferred operators and lookback windows, e.g. 63/126/252 days for quarterly fundamentals and
  3–20 days for news.

Choices remain random within those preferences, and the run seed keeps Resume reproducible.

## Test period defaults

- AutoPilot finalists and the Simulation panel now default to a 3-year test period.
  My Alphas reruns also use 3 years.

A normal signed update, signed with the original maintainer key. The public Windows build excludes Osmosis.
