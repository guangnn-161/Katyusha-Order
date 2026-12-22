# ACE Studio 2.4.1 — Data Explorer dataset unmounting

## Data Explorer

- Deselecting a dataset in the left panel immediately unmounts that dataset's fields and removes
  them from the field selection. Datasets that stay selected are not re-fetched.
- Deselecting every dataset (unticking each one or **Clear**) unmounts all fields and clears the
  field selection.
- Newly selected datasets are mounted incrementally, so adding a dataset fetches only that dataset.

2.4.1 is a normal signed update from 2.4.0 and earlier, signed with the original maintainer key
(`ace-712972e45d64064b`). The public Windows build excludes Osmosis.
