"""Unit tests for voucher handover re-review conclusions, supplements, and idempotency."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from railway_signal_rag.signal_rag_journal import (
    BASIS_ABOLISHED,
    BASIS_MISSING,
    BASIS_TEXT_CORRECTED,
    BASIS_UNCHANGED,
    BASIS_WINDOW_CLOSED,
    RECHECK_CARRY_FORWARD,
    RECHECK_REQUIRED,
    RECHECK_STALE_DURING_REVIEW,
    RC_CITATION_TEXT_CORRECTED,
    RC_REVISION_EPOCH_CHANGED_DURING_REVIEW,
    RC_CONCLUSION_SUPERSEDED_AFTER_UPDATE,
    SignalRagJournalService,
    CitationBasisBinding,
    CitationBasisState,
)


def _binding(voucher_id: str = "VCH-1", rule_id: str = "TG-1", *, row_version: int = 1,
             status: str = "ACTIVE", effective_to: str | None = None,
             text_sha: str = "sha-text-v1", ordinal: int = 0) -> CitationBasisBinding:
    return CitationBasisBinding(
        voucher_id=voucher_id,
        rule_id=rule_id,
        ordinal=ordinal,
        row_version=row_version,
        revision_number=1,
        status=status,
        effective_from="2024-01-01T00:00:00Z",
        effective_to=effective_to,
        raw_text_sha256=text_sha,
    )


def _state(rule_id: str = "TG-1", *, row_version: int = 1, status: str = "ACTIVE",
           effective_to: str | None = None, text_sha: str = "sha-text-v1") -> CitationBasisState:
    return CitationBasisState(
        rule_id=rule_id,
        row_version=row_version,
        revision_number=1,
        status=status,
        effective_from="2024-01-01T00:00:00Z",
        effective_to=effective_to,
        raw_text_sha256=text_sha,
    )


class TestVoucherRecheck(unittest.TestCase):
    """Verify reuse adjudication, supplement immutability, epoch invalidation, and retry idempotency."""

    def _journal_with_voucher(self, tmpdir: str, bindings=(), cited=("TG-1",), epoch="rev-1"):
        svc = SignalRagJournalService(state_dir=tmpdir)
        v = svc.log_voucher(
            session_id="S-RECHECK",
            operator_id="OP-BJN-101",
            policy_epoch_hash="pol-1",
            revision_epoch_hash=epoch,
            pruned_acl_count=1,
            abolished_filtered_count=0,
            ood_abstained=False,
            calibration_ece=0.03,
            cited_rule_ids=tuple(cited),
            status="VERIFIED",
            citation_bindings=tuple(bindings) if bindings else [_binding()],
        )
        return svc, v.voucher_id

    def test_unchanged_basis_returns_carry_forward(self) -> None:
        """All frozen citation fingerprints match the live clause -> ticket may be carried over."""
        with tempfile.TemporaryDirectory() as tmpdir:
            svc, vid = self._journal_with_voucher(tmpdir)
            conclusion = svc.recheck_voucher(
                vid, "OP-BJN-202", recheck_id="RC-1",
                current_revision_epoch_hash="rev-1",
                current_policy_epoch_hash="pol-1",
                current_basis=[_state()],
                as_of_utc="2026-12-06T08:00:00Z",
            )
            self.assertEqual(conclusion.verdict, RECHECK_CARRY_FORWARD)
            self.assertTrue(conclusion.reusable)
            self.assertTrue(conclusion.valid)
            self.assertEqual(conclusion.basis_checks[0].state, BASIS_UNCHANGED)
            self.assertTrue(conclusion.basis_checks[0].reusable)

            readback = svc.read_voucher_recheck(
                vid, current_revision_epoch_hash="rev-1", current_policy_epoch_hash="pol-1",
                current_basis=[_state()], as_of_utc="2026-12-06T08:05:00Z",
            )
            self.assertTrue(readback.carry_forward_allowed)
            self.assertEqual(readback.effective_verdict, RECHECK_CARRY_FORWARD)
            self.assertEqual(len(readback.conclusion_states), 1)
            self.assertTrue(readback.conclusion_states[0].currently_valid)

    def test_corrected_text_under_same_rule_id_blocks_carry_forward(self) -> None:
        """The exact trap: rule_id stays but clause text was corrected; re-search must not be the judge."""
        with tempfile.TemporaryDirectory() as tmpdir:
            svc, vid = self._journal_with_voucher(tmpdir)
            corrected = [_state(row_version=2, text_sha="sha-text-corrected")]
            conclusion = svc.recheck_voucher(
                vid, "OP-BJN-202", recheck_id="RC-2",
                current_revision_epoch_hash="rev-2",
                current_policy_epoch_hash="pol-1",
                current_basis=corrected,
                as_of_utc="2026-12-06T08:00:00Z",
            )
            self.assertEqual(conclusion.verdict, RECHECK_REQUIRED)
            self.assertFalse(conclusion.reusable)
            self.assertTrue(conclusion.valid)  # the finding itself is a valid conclusion
            check = conclusion.basis_checks[0]
            self.assertEqual(check.state, BASIS_TEXT_CORRECTED)
            self.assertIn(RC_CITATION_TEXT_CORRECTED, check.reason_codes)
            self.assertIn(RC_CITATION_TEXT_CORRECTED, conclusion.reason_codes)

            readback = svc.read_voucher_recheck(
                vid, current_revision_epoch_hash="rev-2", current_policy_epoch_hash="pol-1",
                current_basis=corrected, as_of_utc="2026-12-06T08:05:00Z",
            )
            self.assertFalse(readback.carry_forward_allowed)
            self.assertEqual(readback.effective_verdict, RECHECK_REQUIRED)
            self.assertEqual(readback.basis_checks[0].state, BASIS_TEXT_CORRECTED)

    def test_abolished_window_closed_and_missing_citations(self) -> None:
        """Abolished status, closed half-open window, and vanished rule each block reuse."""
        cases = [
            ("abolished", _state(status="ABOLISHED"), BASIS_ABOLISHED),
            ("window", _state(effective_to="2026-01-01T00:00:00Z"), BASIS_WINDOW_CLOSED),
            ("missing", [], BASIS_MISSING),
        ]
        for name, states, expected_state in cases:
            with self.subTest(name=name):
                with tempfile.TemporaryDirectory() as tmpdir:
                    svc, vid = self._journal_with_voucher(tmpdir)
                    as_of = "2026-12-06T08:00:00Z" if name == "window" else None
                    basis = states if isinstance(states, list) else [states]
                    conclusion = svc.recheck_voucher(
                        vid, "OP-2", recheck_id=f"RC-{name}",
                        current_revision_epoch_hash="rev-2", current_policy_epoch_hash="pol-1",
                        current_basis=basis, as_of_utc=as_of,
                    )
                    self.assertEqual(conclusion.verdict, RECHECK_REQUIRED)
                    self.assertFalse(conclusion.reusable)
                    if expected_state == BASIS_MISSING:
                        self.assertEqual(conclusion.basis_checks[0].state, BASIS_MISSING)
                    else:
                        self.assertEqual(conclusion.basis_checks[0].state, expected_state)

    def test_unrelated_rule_epoch_change_does_not_block_own_citation(self) -> None:
        """Per-ticket precision: an unrelated clause correction advances the global epoch but
        the voucher's own bound citations are unchanged -> still CARRY_FORWARD."""
        with tempfile.TemporaryDirectory() as tmpdir:
            bindings = [_binding(rule_id="TG-OWN", ordinal=0)]
            svc, vid = self._journal_with_voucher(tmpdir, bindings=bindings, cited=("TG-OWN",))
            states = [
                _state(rule_id="TG-OWN"),
                _state(rule_id="TG-UNRELATED", row_version=5, text_sha="sha-other-v2"),
            ]
            conclusion = svc.recheck_voucher(
                vid, "OP-2", recheck_id="RC-PRECISION",
                current_revision_epoch_hash="rev-global-after-unrelated-fix",
                current_policy_epoch_hash="pol-1",
                current_basis=states, as_of_utc="2026-12-06T08:00:00Z",
            )
            self.assertEqual(conclusion.verdict, RECHECK_CARRY_FORWARD)
            self.assertTrue(conclusion.reusable)
            own = next(c for c in conclusion.basis_checks if c.rule_id == "TG-OWN")
            self.assertEqual(own.state, BASIS_UNCHANGED)

    def test_late_supplement_is_append_only_and_never_rewrites_basis(self) -> None:
        """Late evidence rows are recorded; voucher fields and bindings stay byte-identical."""
        with tempfile.TemporaryDirectory() as tmpdir:
            svc, vid = self._journal_with_voucher(tmpdir)
            before = svc.get_voucher(vid)
            bindings_before = svc.list_citation_bindings(vid)

            supp = svc.add_evidence_supplement(
                vid, submitter_id="OP-BJN-101", evidence_kind="PHOTO_WORK_ORDER",
                title="现场补拍的衰耗盘铭牌", artifact_ref="photos/2104AG_nameplate.jpg",
                content_sha256="sha-supp-1", note="接班后晚到补证",
                received_at_utc="2026-12-06T22:30:00Z",
            )
            self.assertEqual(supp.voucher_id, vid)
            after = svc.get_voucher(vid)
            bindings_after = svc.list_citation_bindings(vid)
            self.assertEqual(before.cited_rule_ids, after.cited_rule_ids)
            self.assertEqual(before.revision_epoch_hash, after.revision_epoch_hash)
            self.assertEqual(before.policy_epoch_hash, after.policy_epoch_hash)
            self.assertEqual(
                [b.raw_text_sha256 for b in bindings_before],
                [b.raw_text_sha256 for b in bindings_after],
            )

            supplements = svc.list_evidence_supplements(vid)
            self.assertEqual(len(supplements), 1)
            self.assertEqual(supplements[0].supplement_id, supp.supplement_id)

            conclusion = svc.recheck_voucher(
                vid, "OP-BJN-202", recheck_id="RC-WITH-SUPP",
                current_revision_epoch_hash="rev-1", current_policy_epoch_hash="pol-1",
                current_basis=[_state()], as_of_utc="2026-12-06T22:35:00Z",
            )
            self.assertEqual(conclusion.verdict, RECHECK_CARRY_FORWARD)
            self.assertEqual(conclusion.supplement_ids, (supp.supplement_id,))
            self.assertIn("RC_SUPPLEMENT_APPENDED_BASIS_FROZEN", conclusion.reason_codes)

    def test_mid_review_epoch_update_produces_invalid_conclusion(self) -> None:
        """An epoch change between review start and completion voids that conclusion."""
        with tempfile.TemporaryDirectory() as tmpdir:
            svc, vid = self._journal_with_voucher(tmpdir)
            session = svc.begin_voucher_recheck(
                vid, "OP-BJN-202", recheck_id="RC-MID",
                revision_epoch_hash="rev-e1", policy_epoch_hash="pol-1",
                started_at_utc="2026-12-06T08:05:00Z",
            )
            self.assertEqual(session.status, "PENDING")

            changed_states = [_state(row_version=2, text_sha="sha-text-corrected")]
            stale = svc.complete_voucher_recheck(
                "RC-MID",
                current_revision_epoch_hash="rev-e2",
                current_policy_epoch_hash="pol-1",
                current_basis=changed_states,
                as_of_utc="2026-12-06T08:10:00Z",
                concluded_at_utc="2026-12-06T08:10:00Z",
            )
            self.assertEqual(stale.verdict, RECHECK_STALE_DURING_REVIEW)
            self.assertFalse(stale.valid)
            self.assertFalse(stale.reusable)
            self.assertIn(RC_REVISION_EPOCH_CHANGED_DURING_REVIEW, stale.reason_codes)

            readback = svc.read_voucher_recheck(
                vid, current_revision_epoch_hash="rev-e2", current_policy_epoch_hash="pol-1",
                current_basis=changed_states, as_of_utc="2026-12-06T08:12:00Z",
            )
            state = readback.conclusion_states[-1]
            self.assertFalse(state.currently_valid)
            self.assertEqual(state.effective_verdict, RECHECK_STALE_DURING_REVIEW)

    def test_same_recheck_id_timeout_retry_creates_no_new_conclusion(self) -> None:
        """Retrying one re-review with the same id returns the same conclusion and one row."""
        with tempfile.TemporaryDirectory() as tmpdir:
            svc, vid = self._journal_with_voucher(tmpdir)
            kwargs = dict(
                voucher_id=vid, reviewer_id="OP-BJN-202", recheck_id="RC-IDEMPOTENT",
                current_revision_epoch_hash="rev-1", current_policy_epoch_hash="pol-1",
                current_basis=[_state()], as_of_utc="2026-12-06T08:00:00Z",
            )
            first = svc.recheck_voucher(**kwargs)
            retry = svc.recheck_voucher(**kwargs)
            self.assertEqual(first.conclusion_id, retry.conclusion_id)
            self.assertFalse(first.idempotent_replay)
            self.assertTrue(retry.idempotent_replay)
            rows = svc.list_recheck_conclusions(vid)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].conclusion_id, first.conclusion_id)

            # The two-phase completion path is idempotent too.
            svc.begin_voucher_recheck(
                vid, "OP-2", recheck_id="RC-TWO-PHASE",
                revision_epoch_hash="rev-1", policy_epoch_hash="pol-1",
            )
            c1 = svc.complete_voucher_recheck(
                "RC-TWO-PHASE", current_revision_epoch_hash="rev-1",
                current_policy_epoch_hash="pol-1", current_basis=[_state()],
            )
            c2 = svc.complete_voucher_recheck(
                "RC-TWO-PHASE", current_revision_epoch_hash="rev-1",
                current_policy_epoch_hash="pol-1", current_basis=[_state()],
            )
            self.assertEqual(c1.conclusion_id, c2.conclusion_id)
            self.assertTrue(c2.idempotent_replay)
            self.assertEqual(
                len([c for c in svc.list_recheck_conclusions(vid) if c.recheck_id == "RC-TWO-PHASE"]), 1
            )

    def test_carry_conclusion_becomes_stale_on_readback_after_correction(self) -> None:
        """The requested arc: recheck says carry, regulation is corrected, read-back flips to invalid."""
        with tempfile.TemporaryDirectory() as tmpdir:
            svc, vid = self._journal_with_voucher(tmpdir, epoch="rev-before")
            carry = svc.recheck_voucher(
                vid, "OP-2", recheck_id="RC-ORIGINAL",
                current_revision_epoch_hash="rev-before", current_policy_epoch_hash="pol-1",
                current_basis=[_state()], as_of_utc="2026-12-06T08:00:00Z",
            )
            self.assertEqual(carry.verdict, RECHECK_CARRY_FORWARD)

            corrected = [_state(row_version=2, text_sha="sha-corrected")]
            readback = svc.read_voucher_recheck(
                vid, current_revision_epoch_hash="rev-after", current_policy_epoch_hash="pol-1",
                current_basis=corrected, as_of_utc="2026-12-06T09:00:00Z",
            )
            carry_state = next(s for s in readback.conclusion_states if s.conclusion.recheck_id == "RC-ORIGINAL")
            self.assertFalse(carry_state.currently_valid)
            self.assertEqual(carry_state.effective_verdict, RECHECK_REQUIRED)
            self.assertIn(RC_CONCLUSION_SUPERSEDED_AFTER_UPDATE, carry_state.reason_codes)
            self.assertFalse(readback.carry_forward_allowed)

            # A new re-review under the new epoch is a NEW conclusion, not a rewrite of the old one.
            fresh = svc.recheck_voucher(
                vid, "OP-2", recheck_id="RC-NEW-EPOCH",
                current_revision_epoch_hash="rev-after", current_policy_epoch_hash="pol-1",
                current_basis=corrected, as_of_utc="2026-12-06T09:05:00Z",
            )
            self.assertEqual(fresh.verdict, RECHECK_REQUIRED)
            all_conclusions = svc.list_recheck_conclusions(vid)
            self.assertEqual(len(all_conclusions), 2)
            self.assertIn(carry.conclusion_id, {c.conclusion_id for c in all_conclusions})
            self.assertIn(fresh.conclusion_id, {c.conclusion_id for c in all_conclusions})

    def test_recheck_trail_persists_across_service_instances(self) -> None:
        """Conclusions, checks, bindings, and supplements reload from SQLite WAL."""
        with tempfile.TemporaryDirectory() as tmpdir:
            svc1, vid = self._journal_with_voucher(tmpdir)
            svc1.add_evidence_supplement(vid, "OP-1", "KIND", "补证标题")
            svc1.recheck_voucher(
                vid, "OP-2", recheck_id="RC-PERSIST",
                current_revision_epoch_hash="rev-1", current_policy_epoch_hash="pol-1",
                current_basis=[_state()],
            )

            svc2 = SignalRagJournalService(state_dir=tmpdir)
            conclusions = svc2.list_recheck_conclusions(vid)
            self.assertEqual(len(conclusions), 1)
            self.assertEqual(conclusions[0].recheck_id, "RC-PERSIST")
            self.assertEqual(conclusions[0].verdict, RECHECK_CARRY_FORWARD)
            self.assertEqual(len(conclusions[0].basis_checks), 1)
            self.assertEqual(conclusions[0].basis_checks[0].issued.raw_text_sha256, "sha-text-v1")
            self.assertEqual(len(svc2.list_citation_bindings(vid)), 1)
            self.assertEqual(len(svc2.list_evidence_supplements(vid)), 1)

    def test_unknown_voucher_and_recheck_raise_keyerror(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            svc = SignalRagJournalService(state_dir=tmpdir)
            with self.assertRaises(KeyError):
                svc.recheck_voucher(
                    "VCH-GHOST", "OP-2",
                    current_revision_epoch_hash="r", current_policy_epoch_hash="p", current_basis=[],
                )
            with self.assertRaises(KeyError):
                svc.complete_voucher_recheck("RC-GHOST",
                                             current_revision_epoch_hash="r",
                                             current_policy_epoch_hash="p", current_basis=[])

    def test_atomic_manifest_exports_recheck_trail(self) -> None:
        """The JSON manifest includes bindings, supplements, and recheck conclusions."""
        with tempfile.TemporaryDirectory() as tmpdir:
            svc, vid = self._journal_with_voucher(tmpdir)
            svc.add_evidence_supplement(vid, "OP-1", "KIND", "补证")
            svc.recheck_voucher(
                vid, "OP-2", recheck_id="RC-MANIFEST",
                current_revision_epoch_hash="rev-1", current_policy_epoch_hash="pol-1",
                current_basis=[_state()],
            )
            summary = svc.export_json_manifest()
            data = json.loads(Path(summary.export_path).read_text(encoding="utf-8"))
            self.assertEqual(len(data["vouchers"]), 1)
            self.assertEqual(len(data["citation_bindings"]), 1)
            self.assertEqual(len(data["evidence_supplements"]), 1)
            self.assertEqual(len(data["recheck_conclusions"]), 1)
            self.assertEqual(data["recheck_conclusions"][0]["verdict"], RECHECK_CARRY_FORWARD)
            self.assertEqual(len(summary.manifest_sha256), 24)


if __name__ == "__main__":
    unittest.main()
