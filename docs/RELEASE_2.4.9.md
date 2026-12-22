# ACE Studio 2.4.9 - Fundamental datasets visible again

## Fix: missing dataset categories (Fundamental) in Data Explorer

Dataset discovery asked BRAIN for datasets with `theme=false`. That is a filter: it returns only datasets
that are **not** in the current BRAIN theme. Themes rotate, and since October 2026 every fundamental dataset
was left out. Catalogs discovered after that had no Fundamental category at all. Catalogs synced earlier
kept only their older fundamental entries.

- Discovery now asks for every dataset, themed or not. It also reads every page when BRAIN splits the list.
- Catalogs discovered by earlier versions are refreshed automatically. Opening a region in Data Explorer
  sends one discovery request, and the existing list stays usable while it runs. A "missing" catalog sync
  also re-discovers these regions.
- No fields are downloaded again unless you select a dataset whose fields are missing.

A normal signed update, signed with the original maintainer key. The public Windows build excludes Osmosis.
