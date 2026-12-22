"""Freeze source facts on the verified account, never trust a browser-supplied result."""
import hashlib
import json
import re
from uuid import uuid4

from sqlalchemy.exc import IntegrityError

from app.db.base import SessionLocal
from app.db.models import MemeticDraft
from .launch import Conflict, checked

DATA = ("parent_ids", "market", "datasets", "fields", "expressions", "settings", "conflicts")


def token(value):
    return isinstance(value,str) and bool(re.fullmatch("[a-zA-Z0-9_.-]{1,180}", value))


class Drafts:
    def __init__(self, rt, sessions=SessionLocal):
        self.rt, self.sessions = rt, sessions
        self.owner = rt.scope.account

    def read(self, draft_id):
        self.rt.verify()
        with self.sessions() as db:
            row = db.get(MemeticDraft,draft_id)
            if row is None or row.owner != self.owner:
                raise LookupError
            return dict(draft_id=row.draft_id, previous=row.previous, revision=row.revision,
                        owner=hashlib.sha256(self.owner.encode()).hexdigest()[:8],
                        source=row.source,target=row.target,
                        **{name:json.loads(getattr(row,name)) for name in DATA})

    def _result_values(self, items, target):
        first = items[0]
        fields = [list(pair) for pair in dict.fromkeys(tuple(p) for item in items for p in item["fields"])]
        flags = []
        if not fields:
            flags.append("Chưa xác minh được field nguồn.")
        if target == "evolution" and len(fields) > 4:
            flags.append("Evolution nhận tối đa 4 field. Giữ nguyên công thức nhiều field để xem.")
        if not first["settings"].get("nanHandling") or first["settings"].get("decay") is None:
            flags.append("Thiếu decay hoặc NaN handling của nguồn.")
        parent_ids = list(dict.fromkeys(
            key for item in items
            for key in (item["key"], item["alpha_id"], item["run_id"], item["worker_id"],
                        item["lineage"].get("parent_alpha_id")) if key
        ))
        return dict(
            market=first["market"],
            datasets=list(dict.fromkeys(ds for item in items for ds in item["sources"])),
            fields=fields, expressions=[item["expression"] for item in items],
            settings=first["settings"], parent_ids=parent_ids, conflicts=flags,
        )

    def create(self, body):
        self.rt.verify()
        previous = body.get("previous")
        if previous is not None:
            old = self.read(previous)
            if type(body.get("revision")) is not int or old["revision"] != body["revision"]:
                raise Conflict("changed")
            source,target = old["source"],old["target"]
            if source == "results" and target == "evolution":
                raise Conflict("probe_required")
            edits = {"market","datasets","fields"} if source=="data" else {"expressions"}
            if set(body)-edits-{"previous","revision"} or not edits.intersection(body):
                raise ValueError
            value = {k:body.get(k,old[k]) for k in DATA}
            revision = old["revision"]+1
        else:
            source,target = body.get("source"),body.get("target")
            revision = 1
            if source=="data" and target=="memetic" and set(body)=={"source","target","market","datasets","fields"}:
                value = dict(market=body["market"], datasets=body["datasets"],fields=body["fields"],
                             expressions=[],settings={},parent_ids=[],conflicts=[])
            elif set(body) == {"source", "target", "key"} and token(body["key"]):
                if source == "results" and target in ("simulation", "evolution"):
                    if target == "evolution":
                        raise Conflict("probe_required")
                    item = checked(self.rt.call("results", {"key": body["key"]}))["item"]
                    if item is None:
                        raise LookupError
                    value = self._result_values([item], target)
                elif source == "probe" and target == "evolution":
                    items = checked(self.rt.call("results", {"probe_key": body["key"]}))["items"]
                    if not items:
                        raise Conflict("no_probe_seeds")
                    value = self._result_values(items, target)
                else:
                    raise ValueError
            else:
                raise ValueError
        m,fields,sets = value["market"],value["fields"],value["datasets"]
        if (not isinstance(m,dict) or set(m)!={"region","delay","universe"} or
                type(m["delay"]) is not int or m["delay"] not in (0,1)
                or not all(token(m[k]) for k in ("region","universe"))
                or not isinstance(sets,list) or not all(token(d) for d in sets) or len(set(sets))!=len(sets)
                or (source=="data" and not sets) or not isinstance(fields,list)
                or any(not isinstance(p,list) or len(p)!=2 or p[0] not in sets or not token(p[1]) for p in fields)
                or len(set(map(tuple,fields))) != len(fields)):
            raise ValueError
        if source in ("results", "probe"):
            expressions = value["expressions"]
            limit = 4 if source == "probe" else 1
            if (not isinstance(expressions, list) or not 1 <= len(expressions) <= limit
                    or any(not isinstance(expr, str) or not 1 <= len(expr.strip()) <= 30000 for expr in expressions)):
                raise ValueError
            if previous and expressions != old["expressions"]:
                value["conflicts"] = list(dict.fromkeys([*value["conflicts"],"Công thức thay đổi, cần xác minh lại field."]))
        key=uuid4().hex
        self.rt.verify()
        try:
            with self.sessions.begin() as db:
                db.add(MemeticDraft(draft_id=key, previous=previous,revision=revision,owner=self.owner,
                                     source=source,target=target,
                                     **{k:json.dumps(value[k],allow_nan=False) for k in DATA}))
        except IntegrityError:
            raise Conflict("changed") from None
        return self.read(key)

def campaign_probe_payload(terms, *, portable, catalog_ref, schedule, synthetic=False):
    """Build the same seed inputs as the existing Evolution transfer from verified 029 terms."""
    if not 1 <= len(terms) <= 4 or len({term["field"] for term in terms}) != len(terms):
        raise ValueError("Expected one to four distinct probe fields.")
    market = {key: portable[key] for key in ("region", "delay", "universe")}
    return dict(source="probe", market=market, profile=portable, settings=portable["settings"],
                terms=terms, expressions=[term["expression"] for term in terms],
                fields=[[term["dataset"], term["field"]] for term in terms],
                datasets=list(dict.fromkeys(term["dataset"] for term in terms)),
                parent_ids=[term["term_id"] for term in terms], conflicts=[], revision=1,
                catalog_ref=catalog_ref, schedule=schedule, synthetic=synthetic)
