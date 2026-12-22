from __future__ import annotations

import os
import re
from pathlib import Path

_PATTERNS=[
    re.compile(r"(?i)(authorization\s*[:=]\s*bearer\s+)[^\s,;]+"),
    re.compile(r"(?i)((?:api[_-]?key|token|secret|password|passwd)\s*[:=]\s*)[^\s,;]+"),
    re.compile(r"\b(?:sk|gsk|hf)_[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\b[A-Fa-f0-9]{64}\b"),
]
_EMAIL=re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b",re.I)

def redact_text(text:str, *, redact_email:bool=True)->str:
    out=str(text or "")
    for p in _PATTERNS:
        out=p.sub(lambda m:(m.group(1) if m.lastindex else "")+"[REDACTED]",out)
    if redact_email:out=_EMAIL.sub("[REDACTED_EMAIL]",out)
    homes={str(Path.home()),os.environ.get("USERPROFILE",""),os.environ.get("HOME","")}
    for h in sorted((x for x in homes if x),key=len,reverse=True):out=out.replace(h,"~")
    return out

def redact_value(value):
    if isinstance(value,dict):
        out={}
        for k,v in value.items():
            if any(x in str(k).lower() for x in ("password","secret","token","api_key","apikey","private_key")):out[k]="[REDACTED]"
            else:out[k]=redact_value(v)
        return out
    if isinstance(value,list):return [redact_value(x) for x in value]
    if isinstance(value,str):return redact_text(value)
    return value
