# ACE Studio 2.4.6 - Overnight reliability, mounted fields, operator panel

## Overnight runs

- Long BRAIN work (Simulation, AutoPilot, catalog and similar jobs) now keeps Windows awake while it runs.
  The display can still turn off. Before, the PC could sleep and the run simply stopped.
- When the BRAIN session expires mid-run, the run pauses safely as before, but now says so: the
  Simulation panel shows "Paused at HH:MM", how many results were saved, and a **Resume** button.
  Resume re-sends the same request preferring exact cached results, so finished configurations are not re-run.
  This also works after you log in again, because the request is remembered.

## Data Explorer and selected fields

- Fields of the selected datasets are now mounted app-wide. They stay loaded when you move between pages
  and after a reload, without opening Data Explorer first.
- Fixed: a dataset selected before its fields were fetched could show as ready while no fields appeared.
  It is now mounted as soon as its fields become available (on-demand fetch or Data Catalog).
- Mounting each dataset uses a lighter readiness check, so large catalogs mount faster.

## Region and universe options

- Once per app start, after login, ACE compares BRAIN's current region/delay/universe options with the
  local copy and replaces it only when something changed. New regions and universes appear without a manual step.

## Template Studio

- Suggestions follow a rotating plan: complex operators (regressions, correlations, projections, decays…)
  are used first, rotating away from operators suggested recently; each template also gets an arithmetic
  or logical mechanism (alternating) and a scaling/normalisation finish.
- New **From operators** panel: pick one or more operators and ACE builds templates from them - nested in
  every order, combined through arithmetic (spread, ratio, product) and logical (gated, conditional)
  mechanisms, and scaled. Only structurally valid templates within the operator limit are shown.
  **Ask AI with these** asks the LLM for suggestions that must use the picked operators.

## Alpha Lab

- When the selected data has changed since your last visit, Alpha Lab opens clean on the Research step.
  With the same data it opens where you left off. Prompts handed over from Strategy Lab, Prompt Library,
  Results or guided flows are kept.

## Updates

- When an install cannot read the update feed, the header now shows **Update check failed** and Settings
  explains why, instead of silently showing nothing.

A normal signed update, signed with the original maintainer key. The public Windows build excludes Osmosis.
