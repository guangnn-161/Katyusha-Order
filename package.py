#!/usr/bin/env python3
"""ACE Studio secure release/source packager.

Release identity is anchored to the maintainer-owned Ed25519 pair under
``~/.ace_studio_keys``. The private seed is read for signing and is never copied into a build.
The packager also excludes tokens, databases, logs, sessions, caches and private keys.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat, PrivateFormat, NoEncryption

REPO=Path(__file__).resolve().parent
BACKEND=REPO/"backend"
sys.path.insert(0,str(BACKEND))
from app.update import signing  # noqa:E402

KEY_DIR=Path.home()/".ace_studio_keys"
PRIVATE_KEY_FILE=KEY_DIR/"ace_ed25519.key"
PUBLIC_KEY_FILE=KEY_DIR/"ace_ed25519.pub"
TRUST_FILE=REPO/"trusted_release_keys.json"
SOURCE_EXCLUDE_DIRS={".git",".venv","node_modules","__pycache__",".pytest_cache",".claude",
                     "release","pyi_work","pyi_dist","pyi_spec","dist","secrets",".ace_studio_keys"}
SOURCE_EXCLUDE_FILES={".ace_studio_keys.zip","update_token.txt","support_token.txt","session.pkl","ace.log","ace_studio.log",
                      ".env","package_legacy_insecure_DO_NOT_USE.py"}
SOURCE_EXCLUDE_SUFFIX={".pyc",".pyo",".db",".sqlite",".sqlite3",".wal",".shm",".log",
                       ".zip",".exe",".dll",".pyd",".pkl",".key",".pem",".tsbuildinfo"}


def _canonical(x)->bytes:return json.dumps(x,sort_keys=True,separators=(",",":"),ensure_ascii=False).encode("utf-8")

def _key_path(key_id:str="")->Path:return PRIVATE_KEY_FILE

def _load_index()->dict:
    p=KEY_DIR/"index.json"
    if not p.exists():return {"keys":{}}
    return json.loads(p.read_text(encoding="utf-8"))

def _save_index(x:dict):
    KEY_DIR.mkdir(parents=True,exist_ok=True);(KEY_DIR/"index.json").write_text(json.dumps(x,indent=2,sort_keys=True),encoding="utf-8")

def keygen(pin=False,label=""):
    raise SystemExit(f"ACE Studio uses the established maintainer key pair at {PRIVATE_KEY_FILE} and {PUBLIC_KEY_FILE}; automatic key replacement is disabled.")

def pin_key(key_id:str,public_hex:str,status="active",not_before_sequence=1):
    try:bytes.fromhex(public_hex)
    except Exception:raise SystemExit("public key must be raw Ed25519 hex")
    obj={"version":1,"keys":{},"revoked":[]}
    if TRUST_FILE.exists():
        try:obj=json.loads(TRUST_FILE.read_text(encoding="utf-8"))
        except Exception:pass
    obj.setdefault("keys",{})[key_id]={"public_key":public_hex,"status":status,"not_before_sequence":int(not_before_sequence)}
    obj.setdefault("revoked",[])
    TRUST_FILE.write_text(json.dumps(obj,indent=2,sort_keys=True),encoding="utf-8")

def revoke_key(key_id:str):
    obj=json.loads(TRUST_FILE.read_text(encoding="utf-8")) if TRUST_FILE.exists() else {"version":1,"keys":{},"revoked":[]}
    if key_id not in obj.setdefault("revoked",[]):obj["revoked"].append(key_id)
    if key_id in obj.get("keys",{}):obj["keys"][key_id]["status"]="revoked"
    TRUST_FILE.write_text(json.dumps(obj,indent=2,sort_keys=True),encoding="utf-8")

def _resolve_key(key_id=""):
    if not PRIVATE_KEY_FILE.exists() or not PUBLIC_KEY_FILE.exists():
        raise SystemExit(f"ACE Studio signing keys are required at {PRIVATE_KEY_FILE} and {PUBLIC_KEY_FILE}.")
    seed=bytes.fromhex(PRIVATE_KEY_FILE.read_text(encoding="utf-8").strip());sk=Ed25519PrivateKey.from_private_bytes(seed)
    pub=sk.public_key().public_bytes(Encoding.Raw,PublicFormat.Raw).hex()
    stored_pub=PUBLIC_KEY_FILE.read_text(encoding="utf-8").strip().lower()
    if pub!=stored_pub:raise SystemExit("maintainer private/public signing key mismatch")
    fixed_key_id="ace-"+hashlib.sha256(bytes.fromhex(pub)).hexdigest()[:16]
    requested=key_id or os.environ.get("ACE_SIGNING_KEY_ID","")
    if requested and requested!=fixed_key_id:
        raise SystemExit(f"Refusing alternate signing key {requested!r}; expected the user-folder identity {fixed_key_id!r}.")
    return fixed_key_id,sk,pub

def sign_directory(root:Path,*,version:str,key_id="",sequence:int=0):
    root=Path(root);kid,sk,pub=_resolve_key(key_id)
    trust=json.loads(TRUST_FILE.read_text(encoding="utf-8")) if TRUST_FILE.exists() else {}
    rec=(trust.get("keys") or {}).get(kid)
    if not rec or rec.get("public_key")!=pub or rec.get("status","active")!="active":
        raise SystemExit("Refusing to sign: this key is not independently pinned as active in trusted_release_keys.json")
    ok,msg=signing.validate_release_tree(root)
    if not ok:raise SystemExit(f"Refusing to sign unsafe tree: {msg}")
    for name in signing.META_FILES:
        try:(root/name).unlink()
        except FileNotFoundError:pass
    manifest=signing.build_manifest(root);sequence=int(sequence or int(time.time()))
    release={"schema":1,"version":str(version),"sequence":sequence,"key_id":kid,"created_at":int(time.time()),
             "manifest_sha256":hashlib.sha256(_canonical(manifest)).hexdigest()}
    sig=sk.sign(_canonical({"release":release,"manifest":manifest}))
    (root/"MANIFEST.json").write_text(json.dumps(manifest,indent=2,sort_keys=True),encoding="utf-8")
    (root/"RELEASE.json").write_text(json.dumps(release,indent=2,sort_keys=True),encoding="utf-8")
    (root/"MANIFEST.sig").write_text(sig.hex(),encoding="utf-8")
    ok,msg=signing.verify_release(root)
    if not ok:raise SystemExit(f"post-sign verification failed: {msg}")
    return release

def _source_allowed(p:Path)->bool:
    rel=p.relative_to(REPO);parts=rel.parts
    # `data/` at repository root is runtime research state. Source directories named `data`
    # elsewhere (e.g. backend/app/modules/data) are application code and MUST be preserved.
    if parts and parts[0] == "data": return False
    if any(x in SOURCE_EXCLUDE_DIRS for x in parts):return False
    if p.name in SOURCE_EXCLUDE_FILES:return False
    if p.name.startswith(".env") and not p.name.endswith(".example"):return False
    if p.name.endswith(("-wal","-shm")):return False
    if p.suffix.lower() in SOURCE_EXCLUDE_SUFFIX:return False
    if p.name.endswith("~") or p.name.startswith(".coverage"):return False
    return True

def source_files():
    # Prune dependency/build/state trees before traversal (important on Windows/OneDrive).
    for folder, directories, files in os.walk(REPO):
        parent=Path(folder)
        directories[:]=sorted(d for d in directories if d not in SOURCE_EXCLUDE_DIRS
                               and not (parent==REPO and d=="data"))
        for name in sorted(files):
            p=parent/name
            if not p.is_symlink() and _source_allowed(p):yield p.relative_to(REPO).as_posix(),p

def scan_tree(root:Path)->list[str]:
    import re
    findings=[]
    secret_patterns=[
        re.compile(rb"-----BEGIN (?:OPENSSH )?PRIVATE KEY-----\s+[A-Za-z0-9+/=\r\n]{80,}-----END (?:OPENSSH )?PRIVATE KEY-----"),
        re.compile(rb"\bghp_[A-Za-z0-9]{30,}\b"),
        re.compile(rb"\bgithub_pat_[A-Za-z0-9_]{40,}\b"),
        re.compile(rb"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{24,}\b"),
    ]
    for p in root.rglob("*"):
        if not p.is_file():continue
        rel=p.relative_to(root).as_posix();low=p.name.lower()
        if p.name in SOURCE_EXCLUDE_FILES or p.suffix.lower() in {".db",".sqlite",".sqlite3",".wal",".shm",".key",".pem",".log"}:
            findings.append(f"forbidden file: {rel}");continue
        if any(x in low for x in ("private_key","private-key")):findings.append(f"private-key-like filename: {rel}")
        try:data=p.read_bytes()
        except Exception:continue
        if any(pattern.search(data) for pattern in secret_patterns):findings.append(f"credential/private-key signature in: {rel}")
    return findings

def make_source_zip(out:Path):
    tmp=Path(tempfile.mkdtemp(prefix="ace_source_"))/"ace-studio"
    for rel,p in source_files():
        dst=tmp/rel;dst.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(p,dst)
    findings=scan_tree(tmp)
    if findings:raise SystemExit("Source package failed security scan:\n"+"\n".join(findings[:30]))
    out=Path(out);out.parent.mkdir(parents=True,exist_ok=True)
    if out.exists():out.unlink()
    with zipfile.ZipFile(out,"w",zipfile.ZIP_DEFLATED,compresslevel=6) as z:
        for p in tmp.rglob("*"):
            if p.is_file():z.write(p,Path("ace-studio")/p.relative_to(tmp))
    print(f"Wrote clean source archive: {out} ({out.stat().st_size/1024/1024:.1f} MB)")

def verify_target(target:Path):
    target=Path(target);tmp=None
    if target.suffix.lower()==".zip":
        tmp=Path(tempfile.mkdtemp(prefix="ace_verify_"));
        with zipfile.ZipFile(target) as z:
            for m in z.infolist():
                dest=(tmp/m.filename).resolve()
                if tmp.resolve()!=dest and tmp.resolve() not in dest.parents:raise SystemExit("unsafe zip path")
            z.extractall(tmp)
        roots=[p.parent for p in tmp.rglob("RELEASE.json")];target=roots[0] if roots else tmp
    ok,msg=signing.verify_release(target);print(msg)
    if not ok:raise SystemExit(2)

def main():
    ap=argparse.ArgumentParser();sub=ap.add_subparsers(dest="cmd",required=True)
    k=sub.add_parser("keygen");k.add_argument("--pin",action="store_true");k.add_argument("--label",default="")
    p=sub.add_parser("pin");p.add_argument("key_id");p.add_argument("public_key");p.add_argument("--not-before-sequence",type=int,default=1)
    r=sub.add_parser("revoke");r.add_argument("key_id")
    s=sub.add_parser("sign");s.add_argument("dir");s.add_argument("--version",required=True);s.add_argument("--key-id",default="");s.add_argument("--sequence",type=int,default=0)
    v=sub.add_parser("verify");v.add_argument("target")
    src=sub.add_parser("source");src.add_argument("--out",default=str(REPO/"ACE-Studio-source.zip"))
    sc=sub.add_parser("scan");sc.add_argument("path",default=str(REPO),nargs="?")
    b=sub.add_parser("build");b.add_argument("--version",required=True);b.add_argument("--key-id",default="");b.add_argument("--sequence",type=int,default=0)
    a=ap.parse_args()
    if a.__dict__.get("key_id"):os.environ["ACE_SIGNING_KEY_ID"]=a.key_id
    if a.__dict__.get("sequence"):os.environ["ACE_RELEASE_SEQUENCE"]=str(a.sequence)
    if a.cmd=="keygen":keygen(a.pin,a.label)
    elif a.cmd=="pin":pin_key(a.key_id,a.public_key,not_before_sequence=a.not_before_sequence)
    elif a.cmd=="revoke":revoke_key(a.key_id)
    elif a.cmd=="sign":print(sign_directory(Path(a.dir),version=a.version,key_id=a.key_id,sequence=a.sequence))
    elif a.cmd=="verify":verify_target(Path(a.target))
    elif a.cmd=="source":make_source_zip(Path(a.out))
    elif a.cmd=="scan":
        findings=scan_tree(Path(a.path));print("\n".join(findings) if findings else "security scan clean");raise SystemExit(1 if findings else 0)
    elif a.cmd=="build":
        env=dict(os.environ);env["ACE_SIGNING_KEY_ID"]=a.key_id;env["ACE_RELEASE_SEQUENCE"]=str(a.sequence or int(time.time()))
        subprocess.run([sys.executable,str(REPO/"build_pyinstaller.py"),"--version",a.version],cwd=REPO,env=env,check=True)

if __name__=="__main__":main()
