# ACE Studio 2.4.8 - Learning loop, shortlist and auto follow-up

## Research that learns from itself

Every panel now reads the same evidence from your own results.

- **Shared priors:** Alpha Lab, the ensemble, AutoPilot (Alpha Forge) and Template Studio give earlier slots to
  operators that pass more often than your baseline. The estimates are smoothed and need at least 5 results each.
  This only changes the *order* of exploration: the no-repeat operator rotation still applies, so new ideas keep
  being tried. AutoPilot records the operators it favoured in its checkpoint, so Resume stays exact.
- **What we learned (Results & Analytics):** pass rate this period against the previous one, operators that work
  and operators that don't, fields that work, the best universe and neutralization for each region and delay,
  and a list of next hypotheses. Each hypothesis has a **Send to Alpha Lab** button.
- **Since last visit:** a morning report. When you open Results & Analytics, it summarises everything that
  finished since your last visit (overnight queues included): passes, invert leads, the most common failure
  reasons and the strongest results.
- **Submission shortlist:** passing alphas ranked by quality x uniqueness. Uniqueness is 1 minus BRAIN
  self-correlation. Only the best configuration of each idea is listed. Alphas whose correlation is unknown are
  discounted and flagged, and one click checks their evidence.

## Auto follow-up in Simulation

- **Follow up passing alphas with a 3-year test period (up to N):** once the main run finishes, its strongest
  passing alphas run again in the same job with a 3-year test period, using the same settings. The panel shows
  how many held up. This is on by default and capped at N.
- **Queue passing alphas for Evolution:** passing expressions are queued for Evolution variants.
- Both work in Manual and Staged mode.

## Updates

Installs update through the private release feed with their `update_token.txt`, as before. Copies without that
file, and runs from a source ZIP, cannot update in the app.

A normal signed update, signed with the original maintainer key. The public Windows build excludes Osmosis.
