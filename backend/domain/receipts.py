"""Receipts returned by the receiving archive, grouped by reference-card fingerprint.

A certificate seals the reference card fingerprint that cleared the pair.  The
receiving archive confirms, per certificate, whether the shipped sheet was
accepted.  The newest revision per certificate is the effective judgement.  A
group of at least MIN_RECEIPTS effective receipts whose accepted rate trails the
mean original model score of those shipped sheets by more than
TOLERANCE_PERCENTAGE_POINTS opens one investigation ticket per crossing.
"""
from datetime import datetime, timezone
from decimal import Decimal

from fastapi import APIRouter, Depends
from psycopg.types.json import Jsonb

from core.access import allow
from core.db import transaction
from core.errors import DomainError
from domain.contracts import ReceiptIn

router = APIRouter(tags=["Receiving receipts"])

MIN_RECEIPTS = 20
TOLERANCE_PERCENTAGE_POINTS = Decimal("10")
GROUP_LOCK_NAMESPACE = 884402
RECEIPT_FIELDS = "id AS receipt_no,certificate_no,revision,receiving_archive,qualified,observations,recorded_at"

_ASSESS_SQL = """
WITH latest AS (
    SELECT DISTINCT ON (r.certificate_no)
           r.certificate_no,r.revision,r.receiving_archive,r.qualified,r.observations,r.recorded_at
    FROM exchange_receipts r
    ORDER BY r.certificate_no,r.revision DESC
)
SELECT c.certificate_no,c.accession,c.destination,i.exchange_probability,i.retained_probability,
       l.revision,l.qualified,l.observations,l.recorded_at
FROM exchange_certificates c
JOIN pair_inspections i ON i.accession=c.accession
LEFT JOIN latest l
       ON l.certificate_no=c.certificate_no
      AND l.receiving_archive=c.destination
WHERE i.model_evidence->>'reference_sha256'=%s
ORDER BY c.certificate_no
"""


def group_lock(conn, fingerprint: str):
    """Serialize every evaluation and claim of one fingerprint group."""
    conn.execute("SELECT pg_advisory_xact_lock(%s,hashtext(%s))",
                 (GROUP_LOCK_NAMESPACE, fingerprint))


def _decimal(value) -> Decimal:
    return Decimal(str(value))


def _tidy(value: Decimal | None, places: str = "0.000001") -> float | None:
    if value is None:
        return None
    return float(value.quantize(Decimal(places)))


def assess(conn, fingerprint: str) -> dict:
    """Evaluate one fingerprint group from its effective receipts."""
    rows = conn.execute(_ASSESS_SQL, (fingerprint,)).fetchall()
    samples = [row for row in rows if row["revision"] is not None]
    qualified = sum(1 for row in samples if row["qualified"])
    receipts = len(samples)

    qualified_rate = mean_score = gap = None
    if receipts:
        qualified_rate = Decimal(qualified) / Decimal(receipts)
        mean_score = sum((_decimal(row["exchange_probability"]) for row in samples),
                         Decimal(0)) / Decimal(receipts)
        gap = (mean_score - qualified_rate) * Decimal(100)

    out_of_line = (receipts >= MIN_RECEIPTS and gap is not None
                   and gap > TOLERANCE_PERCENTAGE_POINTS)
    return {
        "fingerprint": fingerprint,
        "issued_certificates": len(rows),
        "receipts": receipts,
        "awaiting_receipt": len(rows) - receipts,
        "qualified": qualified,
        "qualified_rate": qualified_rate,
        "mean_score": mean_score,
        "gap_percentage_points": gap,
        "out_of_line": out_of_line,
        "samples": samples,
    }


def group_summary(assessment: dict) -> dict:
    return {
        "fingerprint": assessment["fingerprint"],
        "issued_certificates": assessment["issued_certificates"],
        "receipts": assessment["receipts"],
        "awaiting_receipt": assessment["awaiting_receipt"],
        "qualified": assessment["qualified"],
        "qualified_rate": _tidy(assessment["qualified_rate"]),
        "mean_score": _tidy(assessment["mean_score"]),
        "gap_percentage_points": _tidy(assessment["gap_percentage_points"]),
        "minimum_receipts": MIN_RECEIPTS,
        "tolerance_percentage_points": float(TOLERANCE_PERCENTAGE_POINTS),
        "out_of_line": assessment["out_of_line"],
    }


def group_evidence(assessment: dict) -> dict:
    """JSON-safe snapshot of the receipts and scores a ticket relies on."""
    captured_at = datetime.now(timezone.utc).isoformat()
    return {
        **group_summary(assessment),
        "captured_at": captured_at,
        "receipts": [
            {
                "certificate_no": row["certificate_no"],
                "accession": row["accession"],
                "receiving_archive": row["destination"],
                "revision": row["revision"],
                "qualified": row["qualified"],
                "observations": row["observations"],
                "score": _tidy(_decimal(row["exchange_probability"])),
                "recorded_at": row["recorded_at"].isoformat() if row["recorded_at"] else None,
            }
            for row in assessment["samples"]
        ],
    }


def _set_state(conn, fingerprint: str, out_of_line: bool):
    conn.execute("""
        INSERT INTO receipt_group_states(fingerprint,out_of_line,updated_at)
        VALUES (%s,%s,now())
        ON CONFLICT (fingerprint) DO UPDATE
            SET out_of_line=excluded.out_of_line,updated_at=now()
        """, (fingerprint, out_of_line))


def refresh_group(conn, fingerprint: str) -> dict:
    """Re-evaluate a group and reconcile its pending investigation ticket.

    Must be called inside the group advisory lock held by the caller (the lock
    is re-entrant within one transaction).  A fresh crossing of the tolerance
    line opens exactly one pending ticket; returning within tolerance withdraws
    a ticket that is still waiting to be claimed.
    """
    group_lock(conn, fingerprint)
    assessment = assess(conn, fingerprint)
    previous = conn.execute(
        "SELECT out_of_line FROM receipt_group_states WHERE fingerprint=%s FOR UPDATE",
        (fingerprint,),
    ).fetchone()
    was_out_of_line = bool(previous and previous["out_of_line"])
    _set_state(conn, fingerprint, assessment["out_of_line"])

    if assessment["out_of_line"]:
        if not was_out_of_line:
            snapshot = Jsonb(group_evidence(assessment))
            conn.execute("""
                INSERT INTO investigation_tickets(fingerprint,opening_evidence)
                VALUES (%s,%s)
                ON CONFLICT (fingerprint) WHERE status='pending' DO NOTHING
                """, (fingerprint, snapshot))
    else:
        conn.execute("""
            UPDATE investigation_tickets SET status='withdrawn',withdrawn_at=now()
            WHERE fingerprint=%s AND status='pending'
            """, (fingerprint,))
    return assessment


def _certificate(conn, certificate_no: int, *, lock=False):
    row = conn.execute("""
        SELECT c.certificate_no,c.accession,c.destination,i.model_evidence
        FROM exchange_certificates c
        JOIN pair_inspections i ON i.accession=c.accession
        WHERE c.certificate_no=%s
        """ + (" FOR UPDATE OF c" if lock else ""), (certificate_no,)).fetchone()
    if row is None:
        raise DomainError(404, "Exchange certificate not found")
    return row


def _fingerprint(certificate) -> str:
    evidence = certificate["model_evidence"] or {}
    fingerprint = evidence.get("reference_sha256")
    if not fingerprint:
        raise DomainError(409, "The certificate carries no reference card fingerprint")
    return fingerprint


def _same_receipt(row, archive: str, body: ReceiptIn) -> bool:
    return (row["receiving_archive"] == archive and row["qualified"] == body.qualified
            and (row["observations"] or "") == (body.observations or ""))


def _submission(conn, receipt, fingerprint):
    summary = group_summary(refresh_group(conn, fingerprint))
    summary["ticket"] = conn.execute("""
        SELECT ticket_no,status,opened_at,claimed_at,withdrawn_at
        FROM investigation_tickets WHERE fingerprint=%s ORDER BY ticket_no DESC LIMIT 1
        """, (fingerprint,)).fetchone()
    return {"receipt": receipt, "group": summary}


@router.post("/exchange/certificates/{certificate_no}/receipts", status_code=201)
def submit_receipt(certificate_no: int, body: ReceiptIn, actor=Depends(allow("admin", "operator"))):
    with transaction() as conn:
        certificate = _certificate(conn, certificate_no, lock=True)
        if body.certificate_no is not None and body.certificate_no != certificate_no:
            raise DomainError(409, "Receipt certificate number does not match the certificate path")
        archive = body.receiving_archive.strip()
        if archive != certificate["destination"].strip():
            raise DomainError(409, "Only the receiving archive named on the certificate may return a receipt")
        fingerprint = _fingerprint(certificate)
        group_lock(conn, fingerprint)

        previous = conn.execute("""
            SELECT id AS receipt_no,certificate_no,revision,receiving_archive,qualified,observations,recorded_at
            FROM exchange_receipts WHERE certificate_no=%s ORDER BY revision DESC LIMIT 1
            """, (certificate_no,)).fetchone()
        next_revision = (previous["revision"] + 1) if previous else 1

        if body.revision is not None:
            existing = conn.execute(f"""
                SELECT {RECEIPT_FIELDS} FROM exchange_receipts
                WHERE certificate_no=%s AND revision=%s
                """, (certificate_no, body.revision)).fetchone()
            if existing is not None:
                if _same_receipt(existing, archive, body):
                    return _submission(conn, existing, fingerprint)
                raise DomainError(409, "That receipt revision is already recorded")
            if body.revision != next_revision:
                raise DomainError(409, "Receipt revisions must be appended in order")
            revision = body.revision
        elif previous is not None and _same_receipt(previous, archive, body):
            # Replaying the effective judgement unchanged is not a new revision.
            return _submission(conn, previous, fingerprint)
        else:
            revision = next_revision

        receipt = conn.execute(f"""
            INSERT INTO exchange_receipts
                (certificate_no,receiving_archive,revision,qualified,observations,recorded_by)
            VALUES (%s,%s,%s,%s,%s,%s) RETURNING {RECEIPT_FIELDS}
            """, (certificate_no, archive, revision, body.qualified, body.observations, actor["id"])).fetchone()
        return _submission(conn, receipt, fingerprint)


@router.get("/exchange/certificates/{certificate_no}/receipts")
def list_receipts(certificate_no: int, _actor=Depends(allow())):
    with transaction() as conn:
        certificate = _certificate(conn, certificate_no)
        rows = conn.execute(f"""
            SELECT {RECEIPT_FIELDS} FROM exchange_receipts
            WHERE certificate_no=%s ORDER BY revision DESC
            """, (certificate_no,)).fetchall()
        return {
            "certificate_no": certificate_no,
            "destination": certificate["destination"],
            "fingerprint": _fingerprint(certificate),
            "effective_revision": rows[0]["revision"] if rows else None,
            "receipts": rows,
        }


def _fingerprints(conn):
    return conn.execute("""
        SELECT DISTINCT i.model_evidence->>'reference_sha256' AS fingerprint
        FROM exchange_certificates c
        JOIN pair_inspections i ON i.accession=c.accession
        WHERE i.model_evidence->>'reference_sha256' IS NOT NULL
        ORDER BY 1
        """).fetchall()


def _ticket_brief(conn, fingerprint):
    return conn.execute("""
        SELECT ticket_no,status,opened_at,claimed_at,withdrawn_at
        FROM investigation_tickets WHERE fingerprint=%s
        ORDER BY (status='pending') DESC,ticket_no DESC LIMIT 1
        """, (fingerprint,)).fetchone()


@router.get("/receipt-groups")
def receipt_groups(_actor=Depends(allow())):
    with transaction() as conn:
        groups = []
        for row in _fingerprints(conn):
            assessment = assess(conn, row["fingerprint"])
            groups.append({**group_summary(assessment),
                           "ticket": _ticket_brief(conn, row["fingerprint"])})
        return {"groups": groups}


@router.get("/receipt-groups/{fingerprint}")
def receipt_group(fingerprint: str, _actor=Depends(allow())):
    with transaction() as conn:
        assessment = assess(conn, fingerprint)
        if assessment["issued_certificates"] == 0:
            raise DomainError(404, "No certificate carries that reference card fingerprint")
        tickets = conn.execute("""
            SELECT ticket_no,status,opened_at,claimed_at,withdrawn_at
            FROM investigation_tickets WHERE fingerprint=%s ORDER BY ticket_no DESC
            """, (fingerprint,)).fetchall()
        return {**group_summary(assessment), "evidence": group_evidence(assessment), "tickets": tickets}
