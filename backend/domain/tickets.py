"""Investigation tickets opened when a receipt group trails its original scores.

Rules enforced here:

* Opening is driven by receipt evaluation (see ``domain.receipts``): one ticket
  per fresh crossing of the tolerance line.
* Corrections and claims both go through the same group lock, so they are
  serialized.  A correction that brings the group back within tolerance
  withdraws a ticket that is still ``pending``.
* Claiming only succeeds against the ticket's identity; repeating the claim of
  the same ticket returns the already claimed record instead of creating a new
  case.  Once claimed, the ticket keeps the receipts and scores captured at
  claim time even if later receipts are corrected.
* The detail endpoint always exposes the receipts and scores a ticket relies on.
"""
from fastapi import APIRouter, Depends, Query
from psycopg.types.json import Jsonb

from core.access import allow
from core.db import transaction
from core.errors import DomainError
from domain.receipts import group_evidence, group_lock, refresh_group

router = APIRouter(tags=["Investigation tickets"])

TICKET_FIELDS = """ticket_no,fingerprint,status,opened_at,claimed_at,withdrawn_at,
                   opening_evidence,claim_evidence"""
TICKET_BRIEF_FIELDS = "ticket_no,fingerprint,status,opened_at,claimed_at,withdrawn_at"


def _ticket(conn, ticket_no: int, *, lock=False):
    row = conn.execute(
        f"SELECT {TICKET_FIELDS} FROM investigation_tickets WHERE ticket_no=%s"
        + (" FOR UPDATE" if lock else ""), (ticket_no,)).fetchone()
    if row is None:
        raise DomainError(404, "Investigation ticket not found")
    return row


@router.get("/investigation-tickets")
def list_tickets(status: str | None = Query(None, pattern="^(pending|claimed|withdrawn)$"),
                 fingerprint: str | None = None,
                 limit: int = Query(50, ge=1, le=200), _actor=Depends(allow())):
    with transaction() as conn:
        rows = conn.execute(f"""
            SELECT {TICKET_BRIEF_FIELDS} FROM investigation_tickets
            WHERE (%s::text IS NULL OR status=%s)
              AND (%s::text IS NULL OR fingerprint=%s)
            ORDER BY ticket_no DESC LIMIT %s
            """, (status, status, fingerprint, fingerprint, limit)).fetchall()
        return {"tickets": rows}


@router.get("/investigation-tickets/{ticket_no}")
def ticket_detail(ticket_no: int, _actor=Depends(allow())):
    with transaction() as conn:
        ticket = _ticket(conn, ticket_no)
        evidence = ticket["claim_evidence"] or ticket["opening_evidence"]
        return {**ticket, "evidence": evidence}


def claim(conn, ticket_no: int, actor) -> dict:
    """Claim a pending ticket exactly once under the group lock."""
    lock_row = conn.execute(
        "SELECT fingerprint FROM investigation_tickets WHERE ticket_no=%s", (ticket_no,)).fetchone()
    if lock_row is None:
        raise DomainError(404, "Investigation ticket not found")
    group_lock(conn, lock_row["fingerprint"])

    ticket = _ticket(conn, ticket_no, lock=True)
    if ticket["status"] == "withdrawn":
        raise DomainError(409, "This investigation ticket was withdrawn after the group returned within tolerance")
    if ticket["status"] == "claimed":
        # A retried claim must not open a second case; hand back the sealed record.
        return ticket

    # Re-check under the lock and withdraw a pending sibling if the group is
    # already back within tolerance.  A withdrawal of this ticket raises.
    assessment = refresh_group(conn, ticket["fingerprint"])
    ticket = _ticket(conn, ticket_no, lock=True)
    if ticket["status"] == "withdrawn":
        raise DomainError(409, "The receipt group is back within tolerance; claim is no longer permitted")
    if ticket["status"] != "pending":
        raise DomainError(409, "This investigation ticket is no longer pending")

    return conn.execute(f"""
        UPDATE investigation_tickets
        SET status='claimed',claimed_by=%s,claimed_at=now(),claim_evidence=%s
        WHERE ticket_no=%s RETURNING {TICKET_FIELDS}
        """, (actor["id"], Jsonb(group_evidence(assessment)), ticket_no)).fetchone()


@router.post("/investigation-tickets/{ticket_no}/claim")
def claim_ticket(ticket_no: int, actor=Depends(allow("admin", "operator"))):
    with transaction() as conn:
        return claim(conn, ticket_no, actor)
