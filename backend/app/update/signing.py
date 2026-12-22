"""ACE Studio release trust and integrity verification.

Trust is anchored only in an independently pinned trust store. A downloaded release can never
introduce the key that authenticates itself. Private signing material and runtime/user state are
forbidden from signed release trees.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

META_FILES={"MANIFEST.json","MANIFEST.sig","RELEASE.json"}
FORBIDDEN_ROOT_DIRS={"data",".git",".venv","node_modules","__pycache__",".pytest_cache",".claude"}
FORBIDDEN_NAMES={"session.pkl","ace.log","ace_studio.log","update_token.txt","support_token.txt",
                 ".env",".ace_studio_keys.zip","ace_ed25519.key"}
FORBIDDEN_SUFFIXES={".db",".sqlite",".sqlite3",".wal",".shm",".pem",".key",".log"}
PUBLIC_CERTIFICATE_ASSETS={"_internal/certifi/cacert.pem"}


def _sha256(path:Path)->str:
    h=hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda:f.read(1<<20),b""):h.update(chunk)
    return h.hexdigest()


def canonical(value)->bytes:return json.dumps(value,sort_keys=True,separators=(",",":"),ensure_ascii=False).encode("utf-8")


def _repo_root()->Path:return Path(__file__).resolve().parents[3]


def trust_store_candidates()->list[Path]:
    out=[]
    if os.environ.get("ACE_RELEASE_TRUST_STORE"):out.append(Path(os.environ["ACE_RELEASE_TRUST_STORE"]).expanduser())
    if getattr(sys,"frozen",False):out.append(Path(sys.executable).resolve().parent/"trusted_release_keys.json")
    try:
        from app.core.config import get_settings
        out.append(Path(get_settings().data_dir)/"trusted_release_keys.json")
    except Exception:pass
    out.append(_repo_root()/"trusted_release_keys.json")
    # preserve order while deduplicating
    seen=set();return [x for x in out if not (str(x) in seen or seen.add(str(x)))]


def load_trust_store()->tuple[dict,Path|None]:
    for p in trust_store_candidates():
        try:
            if p.exists():
                obj=json.loads(p.read_text(encoding="utf-8"))
                if isinstance(obj,dict):return obj,p
        except Exception:continue
    return {"version":1,"keys":{},"revoked":[]},None


def trust_status()->dict:
    store,path=load_trust_store();keys=store.get("keys") or {};revoked=set(store.get("revoked") or [])
    active=[k for k,v in keys.items() if isinstance(v,dict) and v.get("status","active")=="active" and k not in revoked]
    return {"configured":bool(active),"active_key_ids":active,"revoked":sorted(revoked),"path":str(path) if path else ""}


def _forbidden(rel:str)->str|None:
    normalized=rel.replace("\\","/").lower()
    p=Path(rel);parts=p.parts
    if parts and parts[0] in FORBIDDEN_ROOT_DIRS:return f"forbidden runtime directory: {parts[0]}"
    name=p.name.lower()
    if name in {x.lower() for x in FORBIDDEN_NAMES}:return f"forbidden runtime/private file: {p.name}"
    if any(name.endswith(x) for x in FORBIDDEN_SUFFIXES) and normalized not in PUBLIC_CERTIFICATE_ASSETS:
        return f"forbidden runtime/private suffix: {p.suffix}"
    if "private" in name and "key" in name:return "private-key-like filename"
    # Generated SDK modules can legitimately describe API fields such as `domain_secret` or
    # `token_count`. PyInstaller places those public dependency files under `_internal`; keep the
    # credential-name tripwire for application/release configuration paths where secrets could be
    # shipped accidentally.
    if (not parts or parts[0].lower() != "_internal") and re.search(
        r"(^|[_-])(token|secret|password)([_-]|\.|$)", name
    ):
        return "credential-like filename"
    return None


def validate_release_tree(root:Path)->tuple[bool,str]:
    root=Path(root)
    for p in root.rglob("*"):
        if not p.is_file():continue
        rel=p.relative_to(root).as_posix();reason=_forbidden(rel)
        if reason:return False,f"{reason}: {rel}"
    return True,"ok"


def iter_files(root:Path):
    root=Path(root)
    for p in sorted(root.rglob("*")):
        if not p.is_file():continue
        rel=p.relative_to(root).as_posix()
        if p.name in META_FILES:continue
        reason=_forbidden(rel)
        if reason:continue
        yield rel,p


def build_manifest(root:Path)->dict:return {rel:_sha256(p) for rel,p in iter_files(root)}


def read_release_metadata(root:Path)->dict:
    p=Path(root)/"RELEASE.json"
    try:return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except Exception:return {}


def _payload(release:dict,manifest:dict)->bytes:return canonical({"release":release,"manifest":manifest})


def verify_release(root:Path)->tuple[bool,str]:
    root=Path(root);ok,msg=validate_release_tree(root)
    if not ok:return ok,msg
    mpath,spath,rpath=root/"MANIFEST.json",root/"MANIFEST.sig",root/"RELEASE.json"
    if not (mpath.exists() and spath.exists() and rpath.exists()):return False,"release is unsigned/incomplete (MANIFEST.json, MANIFEST.sig and RELEASE.json are required)"
    try:manifest=json.loads(mpath.read_text(encoding="utf-8"));release=json.loads(rpath.read_text(encoding="utf-8"));sig=bytes.fromhex(spath.read_text(encoding="utf-8").strip())
    except Exception as e:return False,f"malformed release metadata/signature: {type(e).__name__}"
    if not isinstance(manifest,dict) or not isinstance(release,dict):return False,"manifest/release metadata must be JSON objects"
    key_id=str(release.get("key_id") or "");version=str(release.get("version") or "");sequence=release.get("sequence")
    if not key_id or not version or not isinstance(sequence,int) or sequence<1:return False,"release metadata is missing key_id/version/positive sequence"
    expected_digest=hashlib.sha256(canonical(manifest)).hexdigest()
    if release.get("manifest_sha256")!=expected_digest:return False,"release metadata manifest digest mismatch"
    store,_=load_trust_store();keys=store.get("keys") or {};revoked=set(store.get("revoked") or [])
    if key_id in revoked:return False,f"signing key {key_id!r} is revoked"
    rec=keys.get(key_id)
    if not isinstance(rec,dict) or rec.get("status","active")!="active":return False,f"signing key {key_id!r} is not independently trusted"
    if sequence<int(rec.get("not_before_sequence",1) or 1):return False,"release predates this key's allowed sequence"
    try:pub=bytes.fromhex(str(rec.get("public_key") or ""));Ed25519PublicKey.from_public_bytes(pub).verify(sig,_payload(release,manifest))
    except Exception:return False,"signature INVALID for the independently pinned signing key"
    actual=build_manifest(root)
    if actual!=manifest:
        changed=sorted(set(actual)^set(manifest)) or [k for k in manifest if actual.get(k)!=manifest.get(k)]
        return False,"file integrity FAILED: "+", ".join(changed[:8])
    return True,"ok"
