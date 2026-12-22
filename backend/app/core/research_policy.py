from __future__ import annotations

import json
from pathlib import Path
from threading import RLock

from app.core.config import get_settings

_LOCK=RLock()
_DEFAULT={
    "preset":"balanced",
    "exact_cache":True,
    "llm_enabled":True,
    "llm_store_prompts":False,
    "default_fresh_budget":12,
    "retention_days":{"jobs":30,"audit":365,"research":0,"results":0,"documents":0},
}
_PRESETS={
    "exploratory":{"default_fresh_budget":24,"exact_cache":True},
    "balanced":{"default_fresh_budget":12,"exact_cache":True},
    "exploit_strong_seed":{"default_fresh_budget":10,"exact_cache":True},
    "transfer_study":{"default_fresh_budget":18,"exact_cache":True},
    "low_budget":{"default_fresh_budget":5,"exact_cache":True},
    "robustness_first":{"default_fresh_budget":20,"exact_cache":True},
}


def _path()->Path:return Path(get_settings().data_dir)/"research_policy.json"

def get_policy()->dict:
    with _LOCK:
        out=json.loads(json.dumps(_DEFAULT))
        p=_path()
        if p.exists():
            try:
                raw=json.loads(p.read_text(encoding="utf-8"));out.update({k:v for k,v in raw.items() if k in _DEFAULT})
                if isinstance(raw.get("retention_days"),dict):out["retention_days"]={**_DEFAULT["retention_days"],**raw["retention_days"]}
            except Exception:pass
        return out

def set_policy(updates:dict)->dict:
    allowed=set(_DEFAULT);clean={k:v for k,v in (updates or {}).items() if k in allowed}
    cur=get_policy();cur.update(clean)
    if isinstance(clean.get("retention_days"),dict):cur["retention_days"]={**_DEFAULT["retention_days"],**clean["retention_days"]}
    cur["default_fresh_budget"]=max(0,min(int(cur.get("default_fresh_budget",12)),10000))
    cur["exact_cache"]=bool(cur.get("exact_cache",True));cur["llm_enabled"]=bool(cur.get("llm_enabled",True));cur["llm_store_prompts"]=bool(cur.get("llm_store_prompts",False))
    with _LOCK:_path().write_text(json.dumps(cur,indent=2,sort_keys=True),encoding="utf-8")
    return cur

def apply_preset(name:str)->dict:
    if name not in _PRESETS:raise ValueError(f"unknown preset {name!r}")
    return set_policy({"preset":name,**_PRESETS[name]})

def presets()->dict:return {k:dict(v) for k,v in _PRESETS.items()}
