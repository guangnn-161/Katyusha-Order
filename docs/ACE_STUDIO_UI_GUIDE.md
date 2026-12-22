# ACE Studio UI and Interaction Guide

## Workspace scrolling

The main application page is fixed to the viewport. Dense screens should place scrolling inside the component that owns the long content.

Examples:

- Data Catalog — each workflow panel scrolls independently;
- Data Explorer — dataset and field tables scroll inside their halves;
- Research Graph — result list, graph canvas and inspector are independently bounded;
- Portfolio Lab — controls and result workspace scroll inside the selected workflow;
- Settings — the page stays fixed; only long theme/storage lists scroll inside their cards.

## Loading indicators

Every circular `.spin` indicator uses a continuous rotation animation. The spinner is explicitly exempted from the global reduced-motion animation clamp because a frozen circular ring is ambiguous and looks broken.

Buttons that trigger async API calls but do not render their own spinner receive automatic busy feedback from `useButtonBusyFeedback` while the request is active.

## Data Explorer interaction pattern

The page is intentionally ordered as:

1. market context;
2. selected-data workflow launcher;
3. optional intelligence drawers;
4. datasets;
5. fields.

Semantic search and single-field intelligence are optional drawers so they cannot displace the primary dataset/field workspace.

## Template Studio interaction pattern

The page follows five stages:

1. choose recipe;
2. edit structure;
3. bind data;
4. expand typed variants;
5. review validated expressions.

Operator autocomplete supports keyboard navigation. Recipes are always editable.

## Portfolio Lab interaction pattern

The first choice is the explicit alpha universe. The second choice is the task:

- Build portfolio;
- Evolve portfolios;
- Submission checks;
- Meta-alpha.

Only controls relevant to the selected task appear in the left workflow column.

## Research Graph interaction pattern

The first choice is the research object. The second choice is the question:

- lineage;
- replay;
- coverage;
- clustering.

This prevents lineage, heatmaps, replay controls, clustering inputs, and node inspection from competing on one screen simultaneously.

## Settings interaction pattern

Settings uses three task-oriented tabs—**Workspace**, **AI & Models**, and **Data & Maintenance**—with compact cards inside each fixed-height stage. The page itself does not scroll on desktop. User profile/session controls are intentionally absent from Settings; account state belongs to the global authentication layer. Destructive research reset is visually isolated from routine preferences.

## Authentication landing page

No research UI is rendered behind the sign-in page. The landing screen includes:

- ACE Studio product explanation;
- a visual workspace preview;
- session-gate explanation;
- saved-credential sign-in;
- biometric continuation when required.
