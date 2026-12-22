# ACE Studio v2.3.13

v2.3.13 fixes stale AutoPilot lifecycle state. AutoPilot only displays a running state when the current backend process owns a live worker. Interrupted, cancelled, completed, failed, and orphaned jobs no longer lock the Start button or display “AutoPilot is running”. AutoPilot jobs interrupted by a backend restart are explicitly non-resumable in this release and are presented as historical interrupted runs rather than active work.
