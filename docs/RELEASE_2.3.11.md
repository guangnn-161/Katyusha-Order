# ACE Studio v2.3.11

## AutoPilot diversity

- AutoPilot adds an Operator-Atlas proposal arm backed by the full available REGULAR operator catalog.
- Candidate ordering rotates primary datafields before reuse when the selected field pool permits it.
- Operator signatures are rotated before reuse, then individual operator reuse is balanced.
- Max operators is a ceiling: a value such as 4 allows candidates with one, two, three, or four operators.
- Operator calls are built from parsed parameter contracts, including keyword parameters and conservative type compatibility.

## Lightweight dataset and field mounting

- Data Explorer mounts selected datasets incrementally instead of requesting and rendering every selected dataset in one large wave.
- Client-side mounted field metadata has a bounded budget and visible mounting progress.
- Field rendering is windowed in 500-row increments.
- Large dataset/field arrays are no longer persisted into localStorage; SQLite remains the durable source of truth.
- Selected datafields can be sent directly to AutoPilot in addition to Alpha Lab, Strategy Lab, and Template Studio.

## System Overview accuracy

- Adds Simulations Left Today, calculated against the 5,000 daily allowance from the authoritative daily activity record.
- Active pyramid scopes no longer count every historical pyramid row that ever contained an alpha; the dashboard queries the current period and counts qualifying formulated scopes.

## Osmosis clearing

- Clearing no longer PATCHes `osmosisPoints: 0`, which BRAIN rejects.
- ACE now uses the vendored `ace_lib.set_alpha_properties(..., osmosis_points=None)` removal contract for zeroing a scope.
- Every clear operation performs a live readback and requires every target alpha in the selected region/delay scope to resolve to zero before Apply is unlocked.
