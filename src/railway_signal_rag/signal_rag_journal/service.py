"""Public facade service for troubleshooting voucher logging, reconciliation, and re-review."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

from ..core.signal_db import resolve_writable_state_dir
from .contracts import (
    BasisSheetAuditRecord,
    CitationBasisBinding,
    CitationBasisState,
    EvidenceSupplementRecord,
    InvalidationAuditRecord,
    JournalExportSummary,
    RecheckSession,
    ReconciliationResult,
    VoucherRecheckConclusion,
    VoucherRecheckReadback,
)
from .rag_journal import (
    export_manifest,
    insert_invalidation_record,
    insert_voucher_record,
    query_journal_records,
    reconcile_against_abolished,
)
from . import voucher_recheck as vr


class SignalRagJournalService:
    """Records troubleshooting vouchers, invalidation events, and handover re-review conclusions."""

    def __init__(self, state_dir: str | Path | None = None) -> None:
        self.state_dir = resolve_writable_state_dir(state_dir)
        self.db_path = self.state_dir / "signal_rag_journal.sqlite3"
        self.manifest_path = self.state_dir / "signal_rag_journal_manifest.json"

    @staticmethod
    def _utc_now() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def log_voucher(
        self,
        session_id: str,
        operator_id: str,
        policy_epoch_hash: str,
        revision_epoch_hash: str,
        pruned_acl_count: int,
        abolished_filtered_count: int,
        ood_abstained: bool,
        calibration_ece: float,
        cited_rule_ids: tuple[str, ...],
        status: str,
        citation_bindings: Sequence[CitationBasisBinding] | None = None,
    ) -> BasisSheetAuditRecord:
        """Persist a new troubleshooting basis sheet audit record and its frozen citation bindings."""
        record = BasisSheetAuditRecord(
            voucher_id=f"VCH-{uuid.uuid4().hex[:12]}",
            session_id=session_id,
            operator_id=operator_id,
            recorded_at_utc=self._utc_now(),
            policy_epoch_hash=policy_epoch_hash,
            revision_epoch_hash=revision_epoch_hash,
            pruned_acl_count=pruned_acl_count,
            abolished_filtered_count=abolished_filtered_count,
            ood_abstained=ood_abstained,
            calibration_ece=calibration_ece,
            cited_rule_ids=cited_rule_ids,
            status=status,
        )
        insert_voucher_record(self.db_path, record)
        if citation_bindings:
            bound = [
                b if b.voucher_id == record.voucher_id else _with_voucher(b, record.voucher_id)
                for b in citation_bindings
            ]
            vr.insert_citation_bindings(self.db_path, bound)
        return record

    def log_invalidation(
        self,
        event_id: str,
        target_kind: str,
        rule_id: str,
        new_version: int,
        new_policy_epoch_hash: str,
        new_revision_epoch_hash: str,
        invalidated_modules: tuple[str, ...],
        reason: str,
    ) -> InvalidationAuditRecord:
        """Persist a downstream cache invalidation audit event."""
        record = InvalidationAuditRecord(
            event_id=event_id,
            recorded_at_utc=self._utc_now(),
            target_kind=target_kind,
            rule_id=rule_id,
            new_version=new_version,
            new_policy_epoch_hash=new_policy_epoch_hash,
            new_revision_epoch_hash=new_revision_epoch_hash,
            invalidated_modules=invalidated_modules,
            reason=reason,
        )
        insert_invalidation_record(self.db_path, record)
        return record

    def list_entries(self) -> tuple[list[BasisSheetAuditRecord], list[InvalidationAuditRecord]]:
        """Read all persisted voucher and invalidation audit records."""
        return query_journal_records(self.db_path)

    def get_voucher(self, voucher_id: str) -> BasisSheetAuditRecord:
        """Load a single voucher record by id; raise KeyError when unknown."""
        vouchers, _ = query_journal_records(self.db_path)
        for v in vouchers:
            if v.voucher_id == voucher_id:
                return v
        raise KeyError(f"Unknown voucher_id: {voucher_id}")

    def reconcile(
        self,
        currently_abolished_rule_ids: set[str],
        current_revision_epoch_hash: str,
    ) -> ReconciliationResult:
        """Verify current-epoch vouchers never cite abolished clauses or contradict OOD status."""
        vouchers, invalidations = query_journal_records(self.db_path)
        return reconcile_against_abolished(
            vouchers,
            invalidations,
            currently_abolished_rule_ids,
            current_revision_epoch_hash,
        )

    # ------------------------------------------------------------------
    # Voucher citation bindings (original issuance basis fingerprints)
    # ------------------------------------------------------------------

    def list_citation_bindings(self, voucher_id: str) -> tuple[CitationBasisBinding, ...]:
        """Return the frozen per-citation fingerprints bound at voucher issuance."""
        return vr.query_citation_bindings(self.db_path, voucher_id)

    # ------------------------------------------------------------------
    # Late-arriving evidence supplements (append-only)
    # ------------------------------------------------------------------

    def add_evidence_supplement(
        self,
        voucher_id: str,
        submitter_id: str,
        evidence_kind: str,
        title: str,
        *,
        artifact_ref: str | None = None,
        content_sha256: str | None = None,
        note: str = "",
        received_at_utc: str | None = None,
        supplement_id: str | None = None,
    ) -> EvidenceSupplementRecord:
        """Append late supplementary evidence to a voucher without touching its issuance basis."""
        self.get_voucher(voucher_id)  # validate existence
        now = self._utc_now()
        rec = EvidenceSupplementRecord(
            supplement_id=supplement_id or vr.new_id("SUP"),
            voucher_id=voucher_id,
            received_at_utc=received_at_utc or now,
            submitter_id=submitter_id,
            evidence_kind=evidence_kind,
            title=title,
            artifact_ref=artifact_ref,
            content_sha256=content_sha256,
            note=note,
            created_at_utc=now,
        )
        return vr.insert_supplement(self.db_path, rec)

    # Backward-friendly alias for callers using the shorter domain name.
    add_supplement = add_evidence_supplement

    def list_evidence_supplements(self, voucher_id: str) -> tuple[EvidenceSupplementRecord, ...]:
        """List all late supplement records attached to a voucher (arrival ordered)."""
        return vr.query_supplements(self.db_path, voucher_id)

    # ------------------------------------------------------------------
    # Handover re-review conclusions (idempotent)
    # ------------------------------------------------------------------

    def begin_voucher_recheck(
        self,
        voucher_id: str,
        reviewer_id: str,
        *,
        recheck_id: str | None = None,
        revision_epoch_hash: str,
        policy_epoch_hash: str,
        started_at_utc: str | None = None,
    ) -> RecheckSession:
        """Open a re-review session and pin the epoch observed at review start."""
        self.get_voucher(voucher_id)
        session = RecheckSession(
            recheck_id=recheck_id or vr.new_id("RC"),
            voucher_id=voucher_id,
            reviewer_id=reviewer_id,
            started_at_utc=started_at_utc or self._utc_now(),
            start_revision_epoch_hash=revision_epoch_hash,
            start_policy_epoch_hash=policy_epoch_hash,
            status="PENDING",
        )
        return vr.begin_recheck_session(self.db_path, session)

    def complete_voucher_recheck(
        self,
        recheck_id: str,
        *,
        current_revision_epoch_hash: str,
        current_policy_epoch_hash: str,
        current_basis: Sequence[CitationBasisState],
        as_of_utc: str | None = None,
        concluded_at_utc: str | None = None,
    ) -> VoucherRecheckConclusion:
        """Adjudicate and persist the conclusion for a started recheck.

        Retrying the same ``recheck_id`` after a timeout returns the already stored
        conclusion with ``idempotent_replay=True`` and never inserts a second one.
        """
        session = vr.get_recheck_session(self.db_path, recheck_id)
        if session is None:
            raise KeyError(f"Unknown recheck_id (call begin_voucher_recheck first): {recheck_id}")

        existing = vr.query_recheck_conclusions(self.db_path, recheck_id=recheck_id)
        if existing:
            return _with_replay(existing[0])

        voucher = self.get_voucher(session.voucher_id)
        bindings = vr.query_citation_bindings(self.db_path, voucher.voucher_id)
        supplements = vr.query_supplements(self.db_path, voucher.voucher_id)
        concluded_at = concluded_at_utc or self._utc_now()
        conclusion = vr.build_conclusion(
            conclusion_id=vr.new_id("RCC"),
            session=session,
            voucher_epoch_hashes=(voucher.revision_epoch_hash, voucher.policy_epoch_hash),
            cited_rule_ids=voucher.cited_rule_ids,
            bindings=bindings,
            supplements=supplements,
            current_states=current_basis,
            current_revision_epoch_hash=current_revision_epoch_hash,
            current_policy_epoch_hash=current_policy_epoch_hash,
            started_at_utc=session.started_at_utc,
            concluded_at_utc=concluded_at,
            as_of_utc=as_of_utc or concluded_at,
        )
        inserted = vr.insert_recheck_conclusion(self.db_path, conclusion)
        if not inserted:
            # Concurrent/timeout retry raced the first commit: return the stored conclusion.
            stored = vr.query_recheck_conclusions(self.db_path, recheck_id=recheck_id)
            if stored:
                return _with_replay(stored[0])
        return conclusion

    def recheck_voucher(
        self,
        voucher_id: str,
        reviewer_id: str = "OP-HANDOVER",
        *,
        recheck_id: str | None = None,
        current_revision_epoch_hash: str,
        current_policy_epoch_hash: str,
        current_basis: Sequence[CitationBasisState],
        as_of_utc: str | None = None,
    ) -> VoucherRecheckConclusion:
        """Run a one-shot re-review (begin + complete against the same observed epoch).

        Supplying the same ``recheck_id`` on a timeout retry is idempotent: the original
        conclusion is returned and no new conclusion row is created.
        """
        session = self.begin_voucher_recheck(
            voucher_id,
            reviewer_id,
            recheck_id=recheck_id,
            revision_epoch_hash=current_revision_epoch_hash,
            policy_epoch_hash=current_policy_epoch_hash,
            started_at_utc=as_of_utc,
        )
        return self.complete_voucher_recheck(
            session.recheck_id,
            current_revision_epoch_hash=current_revision_epoch_hash,
            current_policy_epoch_hash=current_policy_epoch_hash,
            current_basis=current_basis,
            as_of_utc=as_of_utc,
            concluded_at_utc=as_of_utc,
        )

    # Shorter alias used by the orchestration layer / integrations.
    perform_recheck = recheck_voucher

    def list_recheck_conclusions(self, voucher_id: str) -> tuple[VoucherRecheckConclusion, ...]:
        """List all persisted recheck conclusions for a voucher, oldest first."""
        return vr.query_recheck_conclusions(self.db_path, voucher_id=voucher_id)

    def read_voucher_recheck(
        self,
        voucher_id: str,
        *,
        current_revision_epoch_hash: str,
        current_policy_epoch_hash: str,
        current_basis: Sequence[CitationBasisState],
        as_of_utc: str | None = None,
    ) -> VoucherRecheckReadback:
        """Read back the voucher's re-review trail adjudicated against the live epoch.

        A stored CARRY_FORWARD conclusion is projected as no-longer-valid when the
        current basis drifted after it was made; the top-level verdict is always the
        authoritative live answer to "which tickets can still be carried forward".
        """
        self.get_voucher(voucher_id)
        bindings = vr.query_citation_bindings(self.db_path, voucher_id)
        supplements = vr.query_supplements(self.db_path, voucher_id)
        conclusions = vr.query_recheck_conclusions(self.db_path, voucher_id=voucher_id)
        return vr.build_readback(
            voucher_id=voucher_id,
            current_revision_epoch_hash=current_revision_epoch_hash,
            current_policy_epoch_hash=current_policy_epoch_hash,
            bindings=bindings,
            supplements=supplements,
            conclusions=conclusions,
            current_states=current_basis,
            as_of_utc=as_of_utc or self._utc_now(),
        )

    # Alias matching the task wording "回读这张单子的结论".
    get_voucher_recheck = read_voucher_recheck
    get_recheck_conclusion = read_voucher_recheck
    review_voucher = recheck_voucher
    record_evidence_supplement = add_evidence_supplement
    list_rechecks = list_recheck_conclusions

    def export_json_manifest(self, output_path: str | Path | None = None) -> JournalExportSummary:
        """Export atomic JSON manifest of all journaled vouchers, events, supplements, and rechecks."""
        vouchers, invalidations = query_journal_records(self.db_path)
        target = Path(output_path) if output_path is not None else self.manifest_path
        bindings = vr.query_citation_bindings(self.db_path)
        supplements = vr.query_supplements(self.db_path)
        conclusions = vr.query_recheck_conclusions(self.db_path)
        return export_manifest(
            target,
            vouchers,
            invalidations,
            recheck_conclusions=conclusions,
            supplements=supplements,
            citation_bindings=bindings,
        )


def _with_voucher(binding: CitationBasisBinding, voucher_id: str) -> CitationBasisBinding:
    """Return a binding copy bound to the persisted voucher id (dataclasses are frozen)."""
    import dataclasses

    return dataclasses.replace(binding, voucher_id=voucher_id)


def _with_replay(conclusion: VoucherRecheckConclusion) -> VoucherRecheckConclusion:
    import dataclasses

    return dataclasses.replace(conclusion, idempotent_replay=True)
