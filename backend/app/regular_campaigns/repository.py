from contextlib import contextmanager
from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import select

from app.db.base import SessionLocal
from .errors import CampaignError
from .identity import digest
from .models import Campaign, Command
from .schema import require_schema
from .scope import checked, local_identity, recheck


class Repository:
    def __init__(self, sessions=SessionLocal, identity=local_identity, *,
                 clock=lambda: datetime.now(timezone.utc), verify_schema=require_schema):
        self.sessions, self.identity = sessions, identity
        self.clock, self.verify_schema = clock, verify_schema

    @contextmanager
    def write(self):
        with self.sessions() as db:
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            self.verify_schema(db)
            yield db
            db.commit()

    def command(self, region, request_id, revision, campaign_id, action, body, update):
        who = checked(self.identity, region)
        key = (who.account, region, request_id)
        request_hash = digest([campaign_id, action, revision, body])
        with self.write() as db:
            recheck(self.identity, who, region)
            old = db.get(Command, key)
            if old is not None:
                if old.digest != request_hash:
                    raise CampaignError("REQUEST_REUSED", "Request already used for a different operation.")
                recheck(self.identity, who, region)
                return self._public_result(old.result)
            campaign = self.find(db, who, region, campaign_id) if campaign_id else None
            if revision != (campaign.revision if campaign else 0):
                raise CampaignError("STALE_REVISION", "Revision changed.",
                                    details={"revision": campaign.revision if campaign else 0})
            result = update(db, who, campaign)
            recheck(self.identity, who, region)
            db.add(Command(owner=key[0], region=key[1], request_id=key[2], digest=request_hash, result=result))
            return result

    @staticmethod
    def find(db, who, region, campaign_id):
        row = db.get(Campaign, campaign_id)
        if not row or (row.owner, row.region) != (who.account, region):
            raise CampaignError("NOT_FOUND", "Campaign unavailable.", status=404)
        return row

    @staticmethod
    def view(row):
        preview = {key: value for key, value in row.preview.items() if key != "generation"} if row.preview else None
        return Repository._public_result(dict(id=row.id, region=row.region, revision=row.revision,
                                               state=row.state, draft=row.draft, preview=preview, result=row.result))

    @staticmethod
    def _public_result(result):
        from app.ops_center.jobs import _public

        preview = result.get("preview")
        if isinstance(preview, dict) and "settings" in preview:
            return {**result, "preview": {**preview, "settings": _public(preview["settings"])}}
        return result

    def create(self, db, who, region, draft):
        row = Campaign(id=str(uuid4()), owner=who.account, region=region, revision=1,
                       state="DRAFT", stop_mode="NONE", draft=draft)
        db.add(row)
        db.flush()
        return self.view(row)

    def get(self, region, campaign_id):
        who = checked(self.identity, region)
        with self.sessions() as db:
            self.verify_schema(db)
            result = self.view(self.find(db, who, region, campaign_id))
        recheck(self.identity, who, region)
        return result

    def list(self, region, *, limit=50, after=None, state=None):
        who = checked(self.identity, region)
        with self.sessions() as db:
            self.verify_schema(db)
            query = select(Campaign).where(Campaign.owner == who.account, Campaign.region == region)
            if after:
                query = query.where(Campaign.id > after)
            if state:
                query = query.where(Campaign.state == state)
            results = [self.view(row) for row in db.scalars(query.order_by(Campaign.id).limit(limit))]
        recheck(self.identity, who, region)
        return results
