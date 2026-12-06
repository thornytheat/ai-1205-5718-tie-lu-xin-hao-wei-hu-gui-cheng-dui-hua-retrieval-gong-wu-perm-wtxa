"""SQLite WAL journal writer, atomic JSON manifest exporter, and consistency auditor."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Sequence

from ..core.signal_db import atomic_write_json, open_wal_sqlite, stable_sha256
from .contracts import (
    BasisSheetAuditRecord,
    CitationBasisBinding,
    CitationBasisCheck,
    EvidenceSupplementRecord,
    InvalidationAuditRecord,
    JournalExportSummary,
    ReconciliationResult,
    VoucherRecheckConclusion,
)


def init_journal_schema(conn: sqlite3.Connection) -> None:
    """Initialize SQLite WAL tables for troubleshooting vouchers and cache invalidations."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS rag_vouchers (
            voucher_id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            operator_id TEXT NOT NULL,
            recorded_at_utc TEXT NOT NULL,
            policy_epoch_hash TEXT NOT NULL,
            revision_epoch_hash TEXT NOT NULL,
            pruned_acl_count INTEGER NOT NULL,
            abolished_filtered_count INTEGER NOT NULL,
            ood_abstained INTEGER NOT NULL,
            calibration_ece REAL NOT NULL,
            cited_rule_ids_json TEXT NOT NULL,
            status TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS invalidation_events (
            event_id TEXT PRIMARY KEY,
            recorded_at_utc TEXT NOT NULL,
            target_kind TEXT NOT NULL,
            rule_id TEXT NOT NULL,
            new_version INTEGER NOT NULL,
            new_policy_epoch_hash TEXT NOT NULL,
            new_revision_epoch_hash TEXT NOT NULL,
            invalidated_modules_json TEXT NOT NULL,
            reason TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS voucher_citation_bindings (
            voucher_id TEXT NOT NULL,
            rule_id TEXT NOT NULL,
            ordinal INTEGER NOT NULL,
            row_version INTEGER NOT NULL,
            revision_number INTEGER NOT NULL,
            status TEXT NOT NULL,
            effective_from TEXT NOT NULL,
            effective_to TEXT,
            raw_text_sha256 TEXT NOT NULL,
            PRIMARY KEY (voucher_id, rule_id)
        );

        CREATE TABLE IF NOT EXISTS voucher_evidence_supplements (
            supplement_id TEXT PRIMARY KEY,
            voucher_id TEXT NOT NULL,
            received_at_utc TEXT NOT NULL,
            submitter_id TEXT NOT NULL,
            evidence_kind TEXT NOT NULL,
            title TEXT NOT NULL,
            artifact_ref TEXT,
            content_sha256 TEXT,
            note TEXT NOT NULL DEFAULT '',
            created_at_utc TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_ves_voucher ON voucher_evidence_supplements(voucher_id);

        CREATE TABLE IF NOT EXISTS voucher_recheck_sessions (
            recheck_id TEXT PRIMARY KEY,
            voucher_id TEXT NOT NULL,
            reviewer_id TEXT NOT NULL,
            started_at_utc TEXT NOT NULL,
            start_revision_epoch_hash TEXT NOT NULL,
            start_policy_epoch_hash TEXT NOT NULL,
            status TEXT NOT NULL,
            concluded_at_utc TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_vrs_voucher ON voucher_recheck_sessions(voucher_id);

        CREATE TABLE IF NOT EXISTS voucher_recheck_conclusions (
            conclusion_id TEXT PRIMARY KEY,
            recheck_id TEXT NOT NULL UNIQUE,
            voucher_id TEXT NOT NULL,
            reviewer_id TEXT NOT NULL,
            started_at_utc TEXT NOT NULL,
            concluded_at_utc TEXT NOT NULL,
            verdict TEXT NOT NULL,
            reusable INTEGER NOT NULL,
            valid INTEGER NOT NULL,
            reason_codes_json TEXT NOT NULL,
            issued_revision_epoch_hash TEXT NOT NULL,
            start_revision_epoch_hash TEXT NOT NULL,
            concluded_revision_epoch_hash TEXT NOT NULL,
            issued_policy_epoch_hash TEXT NOT NULL,
            start_policy_epoch_hash TEXT NOT NULL,
            concluded_policy_epoch_hash TEXT NOT NULL,
            basis_checks_json TEXT NOT NULL,
            supplement_ids_json TEXT NOT NULL,
            detail TEXT NOT NULL DEFAULT '',
            created_at_utc TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_vrc_voucher ON voucher_recheck_conclusions(voucher_id, concluded_at_utc);
        """
    )


def insert_voucher_record(db_path: Path, rec: BasisSheetAuditRecord) -> None:
    """Persist a troubleshooting basis sheet audit record inside an immediate WAL transaction."""
    conn = open_wal_sqlite(db_path)
    try:
        init_journal_schema(conn)
        conn.execute("BEGIN IMMEDIATE;")
        conn.execute(
            """
            INSERT OR REPLACE INTO rag_vouchers (
                voucher_id, session_id, operator_id, recorded_at_utc,
                policy_epoch_hash, revision_epoch_hash, pruned_acl_count,
                abolished_filtered_count, ood_abstained, calibration_ece,
                cited_rule_ids_json, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rec.voucher_id,
                rec.session_id,
                rec.operator_id,
                rec.recorded_at_utc,
                rec.policy_epoch_hash,
                rec.revision_epoch_hash,
                rec.pruned_acl_count,
                rec.abolished_filtered_count,
                1 if rec.ood_abstained else 0,
                rec.calibration_ece,
                json.dumps(list(rec.cited_rule_ids), ensure_ascii=False),
                rec.status,
            ),
        )
        conn.execute("COMMIT;")
    except Exception:
        conn.execute("ROLLBACK;")
        raise
    finally:
        conn.close()


def insert_invalidation_record(db_path: Path, rec: InvalidationAuditRecord) -> None:
    """Persist a policy/revision cache invalidation event in SQLite WAL."""
    conn = open_wal_sqlite(db_path)
    try:
        init_journal_schema(conn)
        conn.execute("BEGIN IMMEDIATE;")
        conn.execute(
            """
            INSERT OR REPLACE INTO invalidation_events (
                event_id, recorded_at_utc, target_kind, rule_id, new_version,
                new_policy_epoch_hash, new_revision_epoch_hash,
                invalidated_modules_json, reason
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rec.event_id,
                rec.recorded_at_utc,
                rec.target_kind,
                rec.rule_id,
                rec.new_version,
                rec.new_policy_epoch_hash,
                rec.new_revision_epoch_hash,
                json.dumps(list(rec.invalidated_modules), ensure_ascii=False),
                rec.reason,
            ),
        )
        conn.execute("COMMIT;")
    except Exception:
        conn.execute("ROLLBACK;")
        raise
    finally:
        conn.close()


def query_journal_records(
    db_path: Path,
) -> tuple[list[BasisSheetAuditRecord], list[InvalidationAuditRecord]]:
    """Load all persisted voucher and invalidation audit records."""
    conn = open_wal_sqlite(db_path)
    try:
        init_journal_schema(conn)
        v_rows = conn.execute("SELECT * FROM rag_vouchers ORDER BY recorded_at_utc ASC, voucher_id ASC").fetchall()
        i_rows = conn.execute("SELECT * FROM invalidation_events ORDER BY recorded_at_utc ASC, event_id ASC").fetchall()
    finally:
        conn.close()

    vouchers = [
        BasisSheetAuditRecord(
            voucher_id=r["voucher_id"],
            session_id=r["session_id"],
            operator_id=r["operator_id"],
            recorded_at_utc=r["recorded_at_utc"],
            policy_epoch_hash=r["policy_epoch_hash"],
            revision_epoch_hash=r["revision_epoch_hash"],
            pruned_acl_count=int(r["pruned_acl_count"]),
            abolished_filtered_count=int(r["abolished_filtered_count"]),
            ood_abstained=bool(r["ood_abstained"]),
            calibration_ece=float(r["calibration_ece"]),
            cited_rule_ids=tuple(json.loads(r["cited_rule_ids_json"])),
            status=r["status"],
        )
        for r in v_rows
    ]
    invalidations = [
        InvalidationAuditRecord(
            event_id=r["event_id"],
            recorded_at_utc=r["recorded_at_utc"],
            target_kind=r["target_kind"],
            rule_id=r["rule_id"],
            new_version=int(r["new_version"]),
            new_policy_epoch_hash=r["new_policy_epoch_hash"],
            new_revision_epoch_hash=r["new_revision_epoch_hash"],
            invalidated_modules=tuple(json.loads(r["invalidated_modules_json"])),
            reason=r["reason"],
        )
        for r in i_rows
    ]
    return vouchers, invalidations


def reconcile_against_abolished(
    vouchers: Sequence[BasisSheetAuditRecord],
    invalidations: Sequence[InvalidationAuditRecord],
    currently_abolished_rule_ids: set[str],
    current_revision_epoch_hash: str,
) -> ReconciliationResult:
    """Verify no voucher at the current revision epoch cites any abolished rule."""
    violations: list[str] = []
    for v in vouchers:
        if v.revision_epoch_hash == current_revision_epoch_hash:
            overlap = set(v.cited_rule_ids) & currently_abolished_rule_ids
            if overlap:
                violations.append(
                    f"Voucher {v.voucher_id} at current epoch cited abolished rules: {sorted(overlap)}"
                )
        if v.ood_abstained and v.cited_rule_ids:
            violations.append(f"Voucher {v.voucher_id} marked ood_abstained=True yet cited {v.cited_rule_ids}")

    return ReconciliationResult(
        total_vouchers=len(vouchers),
        total_invalidations=len(invalidations),
        violations=tuple(violations),
        consistent=len(violations) == 0,
    )


def export_manifest(
    export_path: Path,
    vouchers: Sequence[BasisSheetAuditRecord],
    invalidations: Sequence[InvalidationAuditRecord],
    recheck_conclusions: Sequence[VoucherRecheckConclusion] = (),
    supplements: Sequence[EvidenceSupplementRecord] = (),
    citation_bindings: Sequence[CitationBasisBinding] = (),
) -> JournalExportSummary:
    """Write atomic JSON audit manifest summarizing vouchers, invalidations, and recheck trail."""
    payload = {
        "vouchers": [
            {
                "voucher_id": v.voucher_id,
                "session_id": v.session_id,
                "operator_id": v.operator_id,
                "recorded_at_utc": v.recorded_at_utc,
                "policy_epoch_hash": v.policy_epoch_hash,
                "revision_epoch_hash": v.revision_epoch_hash,
                "pruned_acl_count": v.pruned_acl_count,
                "abolished_filtered_count": v.abolished_filtered_count,
                "ood_abstained": v.ood_abstained,
                "calibration_ece": v.calibration_ece,
                "cited_rule_ids": list(v.cited_rule_ids),
                "status": v.status,
            }
            for v in vouchers
        ],
        "invalidations": [
            {
                "event_id": i.event_id,
                "recorded_at_utc": i.recorded_at_utc,
                "target_kind": i.target_kind,
                "rule_id": i.rule_id,
                "new_version": i.new_version,
                "new_policy_epoch_hash": i.new_policy_epoch_hash,
                "new_revision_epoch_hash": i.new_revision_epoch_hash,
                "invalidated_modules": list(i.invalidated_modules),
                "reason": i.reason,
            }
            for i in invalidations
        ],
        "citation_bindings": [
            {
                "voucher_id": b.voucher_id,
                "rule_id": b.rule_id,
                "ordinal": b.ordinal,
                "row_version": b.row_version,
                "revision_number": b.revision_number,
                "status": b.status,
                "effective_from": b.effective_from,
                "effective_to": b.effective_to,
                "raw_text_sha256": b.raw_text_sha256,
            }
            for b in citation_bindings
        ],
        "evidence_supplements": [
            {
                "supplement_id": s.supplement_id,
                "voucher_id": s.voucher_id,
                "received_at_utc": s.received_at_utc,
                "submitter_id": s.submitter_id,
                "evidence_kind": s.evidence_kind,
                "title": s.title,
                "artifact_ref": s.artifact_ref,
                "content_sha256": s.content_sha256,
                "note": s.note,
                "created_at_utc": s.created_at_utc,
            }
            for s in supplements
        ],
        "recheck_conclusions": [_conclusion_to_manifest_dict(c) for c in recheck_conclusions],
    }
    atomic_write_json(export_path, payload)
    return JournalExportSummary(
        export_path=str(export_path),
        voucher_count=len(vouchers),
        invalidation_count=len(invalidations),
        manifest_sha256=stable_sha256(payload)[:24],
    )


def _check_to_dict(check: CitationBasisCheck) -> dict:
    return {
        "rule_id": check.rule_id,
        "state": check.state,
        "reusable": check.reusable,
        "reason_codes": list(check.reason_codes),
        "detail": check.detail,
        "issued": {
            "rule_id": check.issued.rule_id,
            "ordinal": check.issued.ordinal,
            "row_version": check.issued.row_version,
            "revision_number": check.issued.revision_number,
            "status": check.issued.status,
            "effective_from": check.issued.effective_from,
            "effective_to": check.issued.effective_to,
            "raw_text_sha256": check.issued.raw_text_sha256,
        },
        "current": None
        if check.current is None
        else {
            "rule_id": check.current.rule_id,
            "row_version": check.current.row_version,
            "revision_number": check.current.revision_number,
            "status": check.current.status,
            "effective_from": check.current.effective_from,
            "effective_to": check.current.effective_to,
            "raw_text_sha256": check.current.raw_text_sha256,
        },
    }


def _conclusion_to_manifest_dict(c: VoucherRecheckConclusion) -> dict:
    return {
        "conclusion_id": c.conclusion_id,
        "recheck_id": c.recheck_id,
        "voucher_id": c.voucher_id,
        "reviewer_id": c.reviewer_id,
        "started_at_utc": c.started_at_utc,
        "concluded_at_utc": c.concluded_at_utc,
        "verdict": c.verdict,
        "reusable": c.reusable,
        "valid": c.valid,
        "reason_codes": list(c.reason_codes),
        "issued_revision_epoch_hash": c.issued_revision_epoch_hash,
        "start_revision_epoch_hash": c.start_revision_epoch_hash,
        "concluded_revision_epoch_hash": c.concluded_revision_epoch_hash,
        "issued_policy_epoch_hash": c.issued_policy_epoch_hash,
        "start_policy_epoch_hash": c.start_policy_epoch_hash,
        "concluded_policy_epoch_hash": c.concluded_policy_epoch_hash,
        "basis_checks": [_check_to_dict(chk) for chk in c.basis_checks],
        "supplement_ids": list(c.supplement_ids),
        "detail": c.detail,
    }
