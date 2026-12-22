# ACE Studio v2.2.0-rc.2

This release candidate is a UX, authentication, and documentation hardening pass over the blueprint-complete v2.2.0-rc.1 architecture.

## Primary changes

- Full frontend and backend session gate. No research shell/API access exists without a BRAIN session.
- New product landing/sign-in experience with a dedicated ACE Studio visual preview.
- Explicit sign-out that returns the product to the locked landing page.
- Data Explorer semantic intelligence moved into compact optional drawers.
- Strong selected-data workflow launcher answering what to do after field selection.
- Portfolio Lab rewritten into four task-oriented workflows.
- Research Graph rewritten into Lineage, Evolution Replay, Research Coverage, and PnL Cluster views.
- Template Studio upgraded with editable research recipes, staged composition, structure diagnostics, clearer binding design, typed variant stage, and output review stage.
- Circular loading indicators fixed globally, including environments that advertise reduced motion.
- Transfer Lab returned to the core cross-region / D0-D1 comparison experience; provider/benchmark configuration is no longer part of its default UI.
- Settings rewritten as compact cards/sections and FRED removed from the user-facing key/provider list.
- New comprehensive documentation index, user guide, workflow guide, feature reference, security/session guide, and UI guide.

## Compatibility

The Research-OS persistence model and blueprint-complete backend services are retained. Advanced/legacy independent-regime backend records remain readable for existing research history, but the default Transfer Lab no longer exposes provider configuration controls.
