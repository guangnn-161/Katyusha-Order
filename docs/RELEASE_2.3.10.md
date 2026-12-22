# ACE Studio v2.3.10

## AutoPilot

The autonomous symbolic search workspace is now presented as **AutoPilot** throughout the product. The existing internal `/api/forge` contract and persisted `forge:*` browser keys remain compatible, while the product route and navigation use `/autopilot`. Background jobs are labeled `autopilot`.

## System Overview

System Overview is intentionally reduced to a sharp operational dashboard. Recommended Evidence Checks, evidence-allocation panels, research funnels, and the autonomous-controller tab are removed from this page.

The page now reads the real BRAIN account structures verified from `/users/self` and related account endpoints and displays only useful overview data:

- account level / approval state without exposing email, name, phone, or address;
- IS / OS / PROD alpha summary;
- simulation activity for yesterday, current month, previous month, YTD, and total;
- submission activity for the same periods;
- local submitted-alpha ledger count;
- active pyramid scopes and multiplier summary;
- catalog field/context counts;
- canonical background task state from ACE's job registry;
- direct workspace shortcuts, including AutoPilot and Osmosis.

The live overview endpoint uses the already-valid ACE BRAIN session and never initiates authentication. Responses are cached briefly in memory and can be explicitly refreshed from the UI.

Operator/data-field/dataset account-activity cards are deliberately not shown because the corresponding tested BRAIN activity endpoints returned 404 and ACE does not fabricate replacements.
