"""Data contracts for troubleshooting voucher journaling and epoch consistency audits."""

from __future__ import annotations

from dataclasses import dataclass, field


# ---------------------------------------------------------------------------
# Voucher re-review (交接班凭证复查) vocabulary
# ---------------------------------------------------------------------------

#: 复查结论裁决：原签发依据逐条文比对一致，单子可在交班后直接沿用。
RECHECK_CARRY_FORWARD = "CARRY_FORWARD"
#: 复查结论裁决：原签发依据已被订正/废止/过窗，不得沿用，须按现行依据重新复查换据。
RECHECK_REQUIRED = "RECHECK_REQUIRED"
#: 复查结论裁决：复查进行期间规程纪元发生更新，本次结论按规约不得作为有效结论。
RECHECK_STALE_DURING_REVIEW = "STALE_DURING_REVIEW"
#: 回读模型专用：该凭证尚无任何复查结论。
RECHECK_NO_CONCLUSION = "NO_RECHECK_ON_RECORD"

#: 单条引用依据的比对状态。
BASIS_UNCHANGED = "UNCHANGED"
BASIS_TEXT_CORRECTED = "TEXT_CORRECTED"
BASIS_VERSION_CHANGED = "VERSION_CHANGED"
BASIS_ABOLISHED = "ABOLISHED"
BASIS_WINDOW_CLOSED = "WINDOW_CLOSED"
BASIS_MISSING = "MISSING"

#: 复查原因码（与 docs/SPEC.md 原因码表同族，前缀 RC_ 表示复查裁决）。
RC_BASIS_UNCHANGED = "RC_BASIS_UNCHANGED"
RC_CITATION_RULE_MISSING = "RC_CITATION_RULE_MISSING"
RC_CITATION_ABOLISHED = "RC_CITATION_ABOLISHED"
RC_CITATION_WINDOW_CLOSED = "RC_CITATION_WINDOW_CLOSED"
RC_CITATION_VERSION_CHANGED = "RC_CITATION_ROW_VERSION_CHANGED"
RC_CITATION_TEXT_CORRECTED = "RC_CITATION_TEXT_CORRECTED"
RC_REVISION_EPOCH_CHANGED_DURING_REVIEW = "RC_REVISION_EPOCH_CHANGED_DURING_REVIEW"
RC_POLICY_EPOCH_CHANGED_DURING_REVIEW = "RC_POLICY_EPOCH_CHANGED_DURING_REVIEW"
RC_CONCLUSION_SUPERSEDED_AFTER_UPDATE = "RC_CONCLUSION_SUPERSEDED_AFTER_UPDATE"
RC_SUPPLEMENT_APPENDED_BASIS_FROZEN = "RC_SUPPLEMENT_APPENDED_BASIS_FROZEN"
RC_LEGACY_VOUCHER_EPOCH_DRIFT = "RC_LEGACY_VOUCHER_EPOCH_DRIFT"

#: 裁决码 -> 中文可读结论（CLI/脚本回读展示用）。
VERDICT_LABELS_ZH: dict[str, str] = {
    RECHECK_CARRY_FORWARD: "可沿用（原签发依据未变）",
    RECHECK_REQUIRED: "不得沿用（原签发依据已变更，须重新复查换据）",
    RECHECK_STALE_DURING_REVIEW: "复查途中规程更新，本结论已失效",
    RECHECK_NO_CONCLUSION: "尚无复查结论",
}

BASIS_STATE_LABELS_ZH: dict[str, str] = {
    BASIS_UNCHANGED: "签发依据与现行条文完全一致",
    BASIS_TEXT_CORRECTED: "条文原文经订正（rule_id 未变但内容/摘要已变）",
    BASIS_VERSION_CHANGED: "条文行版本/状态/时效窗已变更",
    BASIS_ABOLISHED: "条文已废止或被替代",
    BASIS_WINDOW_CLOSED: "条文有效窗口已关闭",
    BASIS_MISSING: "签发引用的条文在现行台账中不存在",
}


@dataclass(frozen=True)
class BasisSheetAuditRecord:
    """Audit record emitted for each troubleshooting retrieval & span verification run."""

    voucher_id: str
    session_id: str
    operator_id: str
    recorded_at_utc: str
    policy_epoch_hash: str
    revision_epoch_hash: str
    pruned_acl_count: int
    abolished_filtered_count: int
    ood_abstained: bool
    calibration_ece: float
    cited_rule_ids: tuple[str, ...]
    status: str


@dataclass(frozen=True)
class InvalidationAuditRecord:
    """Audit record emitted whenever rule revocation or ACL tightening invalidates caches."""

    event_id: str
    recorded_at_utc: str
    target_kind: str
    rule_id: str
    new_version: int
    new_policy_epoch_hash: str
    new_revision_epoch_hash: str
    invalidated_modules: tuple[str, ...]
    reason: str


@dataclass(frozen=True)
class ReconciliationResult:
    """Consistency reconciliation verifying zero abolished citations and valid epoch lineage."""

    total_vouchers: int
    total_invalidations: int
    violations: tuple[str, ...] = field(default_factory=tuple)
    consistent: bool = True


@dataclass(frozen=True)
class JournalExportSummary:
    """Manifest export metadata written atomically to disk."""

    export_path: str
    voucher_count: int
    invalidation_count: int
    manifest_sha256: str


@dataclass(frozen=True)
class CitationBasisBinding:
    """Immutable fingerprint of one cited clause captured at voucher issuance.

    This is the *original issuance basis* (原签发依据). Late supplements and later
    regulation corrections never mutate these bindings; a re-review compares against
    this frozen fingerprint rather than re-running the original query (which could
    surface the post-correction clause as if it were the original basis).
    """

    voucher_id: str
    rule_id: str
    ordinal: int
    row_version: int
    revision_number: int
    status: str
    effective_from: str
    effective_to: str | None
    raw_text_sha256: str


@dataclass(frozen=True)
class CitationBasisState:
    """Current authoritative state of a cited clause supplied by the versioner."""

    rule_id: str
    row_version: int
    revision_number: int
    status: str
    effective_from: str
    effective_to: str | None
    raw_text_sha256: str


@dataclass(frozen=True)
class EvidenceSupplementRecord:
    """Late-arriving supplementary evidence (晚到补证).

    Append-only: it is linked to a voucher for audit but can never rewrite the
    voucher's cited rule ids, epoch hashes, citation bindings, or any conclusion.
    """

    supplement_id: str
    voucher_id: str
    received_at_utc: str
    submitter_id: str
    evidence_kind: str
    title: str
    artifact_ref: str | None
    content_sha256: str | None
    note: str
    created_at_utc: str


@dataclass(frozen=True)
class RecheckSession:
    """A re-review attempt identity. ``recheck_id`` is the idempotency key shared
    by timeout retries of the same handover re-check."""

    recheck_id: str
    voucher_id: str
    reviewer_id: str
    started_at_utc: str
    start_revision_epoch_hash: str
    start_policy_epoch_hash: str
    status: str  # PENDING / CONCLUDED


@dataclass(frozen=True)
class CitationBasisCheck:
    """Per-citation comparison between the frozen issuance binding and current state."""

    rule_id: str
    state: str
    reusable: bool
    reason_codes: tuple[str, ...]
    detail: str
    issued: CitationBasisBinding | None = None
    current: CitationBasisState | None = None


@dataclass(frozen=True)
class VoucherRecheckConclusion:
    """Immutable conclusion of one voucher re-review (one per ``recheck_id``)."""

    conclusion_id: str
    recheck_id: str
    voucher_id: str
    reviewer_id: str
    started_at_utc: str
    concluded_at_utc: str
    verdict: str
    reusable: bool
    valid: bool
    reason_codes: tuple[str, ...]
    issued_revision_epoch_hash: str
    start_revision_epoch_hash: str
    concluded_revision_epoch_hash: str
    issued_policy_epoch_hash: str
    start_policy_epoch_hash: str
    concluded_policy_epoch_hash: str
    basis_checks: tuple[CitationBasisCheck, ...]
    supplement_ids: tuple[str, ...]
    detail: str = ""
    idempotent_replay: bool = False


@dataclass(frozen=True)
class RecheckConclusionReadState:
    """Read-back projection of a stored conclusion adjudicated against the live epoch."""

    conclusion: VoucherRecheckConclusion
    currently_valid: bool
    effective_verdict: str
    reason_codes: tuple[str, ...]
    basis_checks: tuple[CitationBasisCheck, ...]


@dataclass(frozen=True)
class VoucherRecheckReadback:
    """Read model for a voucher's re-review trail plus the live carry-forward answer."""

    voucher_id: str
    current_revision_epoch_hash: str
    current_policy_epoch_hash: str
    carry_forward_allowed: bool
    effective_verdict: str
    reason_codes: tuple[str, ...]
    basis_checks: tuple[CitationBasisCheck, ...]
    supplements: tuple[EvidenceSupplementRecord, ...]
    conclusion_states: tuple[RecheckConclusionReadState, ...]


# Alternative naming aliases for integrations / downstream tests.
RecheckConclusion = VoucherRecheckConclusion
RecheckRecord = VoucherRecheckConclusion
RecheckResult = VoucherRecheckReadback
SupplementRecord = EvidenceSupplementRecord
BasisBinding = CitationBasisBinding
BasisState = CitationBasisState
