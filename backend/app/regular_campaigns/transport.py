
"""Contract for trusted campaign workers. API payloads cannot construct evidence."""
from dataclasses import dataclass


@dataclass(frozen=True)
class PostReply:
    status: int
    receipt: str | None = None
    retry_after: str | None = None
    rejected: bool = False


@dataclass(frozen=True)
class ChildProof:
    trial: str
    receipt_id: str
    received: bool
    evidence: dict | None = None


@dataclass(frozen=True)
class GroupRead:
    status: int
    job_id: str | None = None
    manifest: str | None = None
    receipt: str | None = None
    children: tuple[ChildProof, ...] = ()
    retry_after: str | None = None
