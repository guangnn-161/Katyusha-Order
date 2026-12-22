# ACE Studio v2.3.5 — Evolution workspace and release identity

v2.3.5 improves Evolution Lab presentation and restores ACE Studio's established release-signing identity.

## Changes

- Restyled the Preview and Live Evolution selector so both research paths are clear and usable.
- Keeps generated Preview candidates prominent in the right-side expression ledger.
- Moves dense Preview and Live intelligence into expandable sections.
- Signs releases exclusively with the verified maintainer key pair under `~/.ace_studio_keys`.
- Rejects alternate signing identities and disables automatic release-key replacement.
- Excludes the experimental Osmosis Allocator from this release.
- Updates all source and interface version markers to 2.3.5.

## Verification

- 198 backend tests passed.
- Frontend production build passed.
- Signed PyInstaller archive independently verified.
- Release contains no Osmosis modules and no private signing material.
