"""Per-account niche: each account mines its own dataset / universe / window, so several accounts run from the same
folder never converge on the same alphas.

du_lieu/niches.json = {account: {"datasets": [...], "idx": 0, "region", "universe", "delay", "window", "neut"}}.
A new account takes the dataset, universe and window the fewest other accounts use. Rotation (restart at the
dataset level) moves idx to the next dataset of its own list. Edit the file by hand to pin a niche.
"""
from __future__ import annotations

import collections
import json
from pathlib import Path

# Keep a single data root for the existing queue, checkpoints and account locks.
from app.memetic.identity import grand_root

ROOT = grand_root()
FILE = ROOT / "niches.json"
REGION = "USA"
# USA datasets available to a regular account, most fields first
DATASETS = ["analyst4", "fundamental6", "news12", "fundamental2", "pv13", "news18", "option9", "option8", "model16",
            "model51", "socialmedia12", "pv1", "socialmedia8"]
UNIVERSES = ["TOP3000", "TOP1000", "TOP2000", "TOP500"]
WINDOWS = [22, 44, 66, 88, 110, 132, 154, 176, 198, 220, 242, 264]
NEUTS = ["SUBINDUSTRY", "INDUSTRY", "SECTOR"]


def dataset(n: dict) -> str:
    return n["datasets"][n["idx"]]
