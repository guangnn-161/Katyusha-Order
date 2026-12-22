# ACE Studio 2.4.3 — Fast catalog: on-demand fields and cheaper crawls

A full account crawl took hours (one measured run: 1,611 dataset fetches in 189 minutes). Most of that
time was spent on avoidable requests and on BRAIN rate-limit waits that were invisible.

## Data Explorer fetches what you need, when you need it

- Opening a region, delay and universe that has never been synchronized discovers its datasets with one
  request, so every market becomes browsable in seconds.
- Selecting a dataset whose fields are not stored for that market fetches just that dataset's fields
  automatically and mounts them. A **Fetch fields for N selected** button covers retries and bulk selections.
- No full catalog crawl is needed before research.

## Catalog crawls need far fewer requests

- **First page once.** Each dataset's first page of fields was downloaded twice (once for the count, once
  for the rows). Most datasets fit on one page, so this removes roughly 40% of field requests.
- **Universe reuse.** Field lists are fetched first in the largest universe of each region and delay. In the
  other universes a single count request verifies the list; when counts match it is reused instead of paging
  every field again (for example USA's 65,000 fields in TOP1000/2000/500/200). Different counts trigger a
  full fetch. Reused datasets show **fields reused**; selecting one in Data Explorer fetches its exact
  per-universe coverage and alpha counts.
- **Visible throttling.** When BRAIN asks ACE to wait, progress says so and adaptive mode backs off.
- Data Catalog's discovery-only run is now labelled **Discover all markets · datasets only (fast)**.
- Mounting fields continues while the browser tab is in the background.

Existing catalog data remains valid; nothing needs to be re-fetched.

A normal signed update, signed with the original maintainer key. The public Windows build excludes Osmosis.
