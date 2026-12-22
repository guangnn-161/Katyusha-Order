# ACE Studio 2.4.4 - Results fix, full-depth Alpha Lab, fast Template Studio

## Fixed: Results page error "Out of range float values are not JSON compliant: nan"

BRAIN's submission-check table can leave cells empty (for example `competitions`). pandas turns those into
NaN, which was stored with the simulation and then broke every response that included it.

- Submission checks are now stored with empty values as null.
- Every API response converts NaN/Infinity to null, so rows saved by earlier versions load again.

## Alpha Lab uses the operator count you set

With max operators 3, about half of a batch used to have a single operator and 21% reused `ts_delay`.

- Alpha Lab builds candidates with exactly the requested number of operators, adding supporting
  operators from every one-input transform in the catalog, least-used first.
- Two-input operators on a single field use a varied same-field transform (mean, median, decay, min,
  max, backfill, delay) instead of always `ts_delay(x, 5)`.
- Selection takes full-depth candidates across every core operator first and avoids repeated operators.
- The LLM prompt asks for exactly N operators, each changing the signal, with varied supporting operators.
- AutoPilot still treats the maximum as a ceiling and keeps a mix of depths.

## Template Studio: preview and validate in seconds

- Each expansion rebuilt the whole operator catalog from the database to check arity (about 150 ms per
  expression). It is now built once, and each template shape (template plus field type and reducer) is
  validated once and reused. Measured: 9,072 expansions from 60 fields in 0.3 s; 944 used to take 146 s.
- Results are shown 50 per page, and very large previews are no longer written to browser storage.
- LLM template and field suggestions treat max operators as a ceiling: AT MOST N, fewer when cleaner,
  with varied depth. When VECTOR fields are selected one operator is reserved for the vec_* reducer.
  Suggestions over the limit are discarded.

A normal signed update, signed with the original maintainer key. The public Windows build excludes Osmosis.
