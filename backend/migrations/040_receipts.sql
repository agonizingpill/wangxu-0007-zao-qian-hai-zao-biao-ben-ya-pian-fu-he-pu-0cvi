-- Receipts returned by the receiving archive, grouped by the reference card
-- fingerprint sealed into the inspection behind each exchange certificate.
CREATE TABLE exchange_receipts (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    certificate_no bigint NOT NULL REFERENCES exchange_certificates(certificate_no),
    receiving_archive text NOT NULL,
    revision integer NOT NULL CHECK (revision >= 1),
    qualified boolean NOT NULL,
    observations text,
    recorded_by bigint NOT NULL REFERENCES users(id),
    recorded_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE(certificate_no, revision)
);
CREATE INDEX exchange_receipts_certificate ON exchange_receipts(certificate_no, revision DESC);

CREATE TABLE receipt_group_states (
    fingerprint text PRIMARY KEY,
    out_of_line boolean NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE investigation_tickets (
    ticket_no bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    fingerprint text NOT NULL,
    status text NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'claimed', 'withdrawn')),
    opening_evidence jsonb NOT NULL,
    claim_evidence jsonb,
    opened_at timestamptz NOT NULL DEFAULT now(),
    claimed_by bigint REFERENCES users(id),
    claimed_at timestamptz,
    withdrawn_at timestamptz,
    CHECK ((status = 'claimed') = (claimed_by IS NOT NULL AND claimed_at IS NOT NULL)),
    CHECK (claim_evidence IS NULL OR status = 'claimed'),
    CHECK ((status = 'withdrawn') = (withdrawn_at IS NOT NULL))
);
CREATE INDEX investigation_tickets_fingerprint ON investigation_tickets(fingerprint, ticket_no DESC);
-- A group can have at most one ticket waiting to be claimed at any moment.
CREATE UNIQUE INDEX one_pending_ticket_per_group
    ON investigation_tickets(fingerprint) WHERE status = 'pending';
