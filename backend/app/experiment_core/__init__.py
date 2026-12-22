"""Shared experiment/search kernel.

Submodules are intentionally imported lazily.  Importing `app.experiment_core.errors`, for
example, must not pull the FastExpr parser or optimizer stack into application startup.
"""
