"""Voucher handover re-review (凭证复查) storage and deterministic basis adjudication.

Invariants implemented here
---------------------------
1. **Basis-bound reuse decision** — a ticket may be carried forward (沿用) only when
   every clause bound to the voucher at issuance is still at the exact same
   ``(row_version, status, effective window, raw_text_sha256)``. The re-review never
   re-runs the original problem search: a fresh retrieval by the original query can
   return the *post-correction* clause, which must not be mistaken for the original
   issuance basis.
2. **Late supplements are append-only** — ``voucher_evidence_supplements`` rows are
   linked to the voucher but never update ``rag_vouchers``, citation bindings, or
   conclusions.
3. **Epoch boundary invalidation** — a review whose start epoch differs from the
   epoch observed at completion crossed a regulation/policy update mid-review; its
   conclusion is persisted with ``valid=False`` (``STALE_DURING_REVIEW``) and can
   never be read back as a valid current conclusion. A previously valid carry-forward
   conclusion is likewise projected as stale on read-back once the live basis drifts.
4. **Idempotent retries** — ``recheck_id`` is the identity of one review; the
   conclusions table has ``UNIQUE(recheck_id)``, so a timeout retry returns the
   already-committed conclusion instead of adding a second one.

The module depends only on ``core.signal_db`` and the journal contracts, preserving
the package DAG (the orchestration layer supplies current versioner states).
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

from ..core.signal_db import open_wal_sqlite
from .contracts import (
    BASIS_ABOLISHED,
    BASIS_MISSING,
    BASIS_UNCHANGED,
    BASIS_VERSION_CHANGED,
    BASIS_WINDOW_CLOSED,
    BASIS_TEXT_CORRECTED,
    CitationBasisBinding,
    CitationBasisCheck,
    CitationBasisState,
    EvidenceSupplementRecord,
    RECHECK_CARRY_FORWARD,
    RECHECK_REQUIRED,
    RECHECK_STALE_DURING_REVIEW,
    RC_BASIS_UNCHANGED,
    RC_CITATION_ABOLISHED,
    RC_CITATION_RULE_MISSING,
    RC_CITATION_VERSION_CHANGED,
    RC_CITATION_WINDOW_CLOSED,
    RC_CITATION_TEXT_CORRECTED,
    RC_CONCLUSION_SUPERSEDED_AFTER_UPDATE,
    RC_LEGACY_VOUCHER_EPOCH_DRIFT,
    RC_POLICY_EPOCH_CHANGED_DURING_REVIEW,
    RC_REVISION_EPOCH_CHANGED_DURING_REVIEW,
    RC_SUPPLEMENT_APPENDED_BASIS_FROZEN,
    RecheckConclusionReadState,
    RecheckSession,
    VoucherRecheckConclusion,
    VoucherRecheckReadback,
)
from .rag_journal import init_journal_schema

# Statuses that mean a clause may no longer ground a troubleshooting conclusion.
_ABOLISHED_STATUSES = {"ABOLISHED", "REVOKED", "SUPERSEDED"}


def utc_now_iso() -> str:
    """Second-resolution UTC timestamp matching the rest of the journal."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _dedup(codes: Sequence[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    out: list[str] = []
    for code in codes:
        if code and code not in seen:
            seen.add(code)
            out.append(code)
    return tuple(out)


# ---------------------------------------------------------------------------
# Citation binding persistence (frozen issuance basis)
# ---------------------------------------------------------------------------


def insert_citation_bindings(db_path: Path, bindings: Sequence[CitationBasisBinding]) -> None:
    """Persist the per-citation fingerprints captured at voucher issuance."""
    if not bindings:
        return
    conn = open_wal_sqlite(db_path)
    try:
        init_journal_schema(conn)
        conn.execute("BEGIN IMMEDIATE;")
        for b in bindings:
            conn.execute(
                """
                INSERT OR REPLACE INTO voucher_citation_bindings (
                    voucher_id, rule_id, ordinal, row_version, revision_number,
                    status, effective_from, effective_to, raw_text_sha256
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    b.voucher_id,
                    b.rule_id,
                    b.ordinal,
                    b.row_version,
                    b.revision_number,
                    b.status,
                    b.effective_from,
                    b.effective_to,
                    b.raw_text_sha256,
                ),
            )
        conn.execute("COMMIT;")
    except Exception:
        conn.execute("ROLLBACK;")
        raise
    finally:
        conn.close()


def query_citation_bindings(
    db_path: Path, voucher_id: str | None = None
) -> tuple[CitationBasisBinding, ...]:
    """Load citation bindings for one voucher (or all vouchers), ordinal ordered."""
    conn = open_wal_sqlite(db_path)
    try:
        init_journal_schema(conn)
        if voucher_id is None:
            rows = conn.execute(
                "SELECT * FROM voucher_citation_bindings ORDER BY voucher_id ASC, ordinal ASC, rule_id ASC"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM voucher_citation_bindings WHERE voucher_id = ? ORDER BY ordinal ASC, rule_id ASC",
                (voucher_id,),
            ).fetchall()
    finally:
        conn.close()
    return tuple(
        CitationBasisBinding(
            voucher_id=r["voucher_id"],
            rule_id=r["rule_id"],
            ordinal=int(r["ordinal"]),
            row_version=int(r["row_version"]),
            revision_number=int(r["revision_number"]),
            status=r["status"],
            effective_from=r["effective_from"],
            effective_to=r["effective_to"],
            raw_text_sha256=r["raw_text_sha256"],
        )
        for r in rows
    )


# ---------------------------------------------------------------------------
# Late evidence supplements (append-only)
# ---------------------------------------------------------------------------


def insert_supplement(db_path: Path, rec: EvidenceSupplementRecord) -> EvidenceSupplementRecord:
    """Append a late-arriving supplement record. Never touches the voucher basis."""
    conn = open_wal_sqlite(db_path)
    try:
        init_journal_schema(conn)
        conn.execute("BEGIN IMMEDIATE;")
        conn.execute(
            """
            INSERT INTO voucher_evidence_supplements (
                supplement_id, voucher_id, received_at_utc, submitter_id, evidence_kind,
                title, artifact_ref, content_sha256, note, created_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rec.supplement_id,
                rec.voucher_id,
                rec.received_at_utc,
                rec.submitter_id,
                rec.evidence_kind,
                rec.title,
                rec.artifact_ref,
                rec.content_sha256,
                rec.note,
                rec.created_at_utc,
            ),
        )
        conn.execute("COMMIT;")
    except Exception:
        conn.execute("ROLLBACK;")
        raise
    finally:
        conn.close()
    return rec


def query_supplements(db_path: Path, voucher_id: str | None = None) -> tuple[EvidenceSupplementRecord, ...]:
    """Load supplement records for one voucher (or all), arrival ordered."""
    conn = open_wal_sqlite(db_path)
    try:
        init_journal_schema(conn)
        if voucher_id is None:
            rows = conn.execute(
                "SELECT * FROM voucher_evidence_supplements ORDER BY received_at_utc ASC, supplement_id ASC"
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT * FROM voucher_evidence_supplements
                WHERE voucher_id = ? ORDER BY received_at_utc ASC, supplement_id ASC
                """,
                (voucher_id,),
            ).fetchall()
    finally:
        conn.close()
    return tuple(
        EvidenceSupplementRecord(
            supplement_id=r["supplement_id"],
            voucher_id=r["voucher_id"],
            received_at_utc=r["received_at_utc"],
            submitter_id=r["submitter_id"],
            evidence_kind=r["evidence_kind"],
            title=r["title"],
            artifact_ref=r["artifact_ref"],
            content_sha256=r["content_sha256"],
            note=r["note"],
            created_at_utc=r["created_at_utc"],
        )
        for r in rows
    )


# ---------------------------------------------------------------------------
# Recheck sessions (idempotency identity)
# ---------------------------------------------------------------------------


def begin_recheck_session(db_path: Path, session: RecheckSession) -> RecheckSession:
    """Create a PENDING recheck session; replaying the same ``recheck_id`` is a no-op."""
    conn = open_wal_sqlite(db_path)
    try:
        init_journal_schema(conn)
        conn.execute("BEGIN IMMEDIATE;")
        conn.execute(
            """
            INSERT OR IGNORE INTO voucher_recheck_sessions (
                recheck_id, voucher_id, reviewer_id, started_at_utc,
                start_revision_epoch_hash, start_policy_epoch_hash, status, concluded_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, 'PENDING', NULL)
            """,
            (
                session.recheck_id,
                session.voucher_id,
                session.reviewer_id,
                session.started_at_utc,
                session.start_revision_epoch_hash,
                session.start_policy_epoch_hash,
            ),
        )
        conn.execute("COMMIT;")
    except Exception:
        conn.execute("ROLLBACK;")
        raise
    finally:
        conn.close()
    existing = get_recheck_session(db_path, session.recheck_id)
    return existing if existing is not None else session


def get_recheck_session(db_path: Path, recheck_id: str) -> RecheckSession | None:
    conn = open_wal_sqlite(db_path)
    try:
        init_journal_schema(conn)
        r = conn.execute(
            "SELECT * FROM voucher_recheck_sessions WHERE recheck_id = ?", (recheck_id,)
        ).fetchone()
    finally:
        conn.close()
    if r is None:
        return None
    return RecheckSession(
        recheck_id=r["recheck_id"],
        voucher_id=r["voucher_id"],
        reviewer_id=r["reviewer_id"],
        started_at_utc=r["started_at_utc"],
        start_revision_epoch_hash=r["start_revision_epoch_hash"],
        start_policy_epoch_hash=r["start_policy_epoch_hash"],
        status=r["status"],
    )


# ---------------------------------------------------------------------------
# Pure adjudication
# ---------------------------------------------------------------------------


def evaluate_basis_checks(
    bindings: Sequence[CitationBasisBinding],
    current_states: Sequence[CitationBasisState],
    as_of_utc: str | None = None,
) -> tuple[CitationBasisCheck, ...]:
    """Compare each frozen issuance binding with the authoritative current clause state.

    Deterministic and side-effect free; no retrieval is performed.
    """
    current_by_id = {s.rule_id: s for s in current_states}
    checks: list[CitationBasisCheck] = []
    for b in sorted(bindings, key=lambda x: (x.ordinal, x.rule_id)):
        current = current_by_id.get(b.rule_id)
        if current is None:
            checks.append(
                CitationBasisCheck(
                    rule_id=b.rule_id,
                    state=BASIS_MISSING,
                    reusable=False,
                    reason_codes=(RC_CITATION_RULE_MISSING,),
                    detail=f"签发引用条文 {b.rule_id} 在现行规程台账中已不存在。",
                    issued=b,
                    current=None,
                )
            )
            continue

        if current.status in _ABOLISHED_STATUSES:
            checks.append(
                CitationBasisCheck(
                    rule_id=b.rule_id,
                    state=BASIS_ABOLISHED,
                    reusable=False,
                    reason_codes=(RC_CITATION_ABOLISHED,),
                    detail=f"条文 {b.rule_id} 现行状态为 {current.status}，原签发依据已作废/被替代。",
                    issued=b,
                    current=current,
                )
            )
            continue

        if as_of_utc is not None and current.effective_to is not None and as_of_utc >= current.effective_to:
            checks.append(
                CitationBasisCheck(
                    rule_id=b.rule_id,
                    state=BASIS_WINDOW_CLOSED,
                    reusable=False,
                    reason_codes=(RC_CITATION_WINDOW_CLOSED,),
                    detail=(
                        f"条文 {b.rule_id} 有效窗口 [{current.effective_from}, {current.effective_to}) "
                        f"在复查时刻 {as_of_utc} 已关闭。"
                    ),
                    issued=b,
                    current=current,
                )
            )
            continue

        if current.raw_text_sha256 != b.raw_text_sha256:
            codes = [RC_CITATION_TEXT_CORRECTED]
            if current.row_version != b.row_version:
                codes.append(RC_CITATION_VERSION_CHANGED)
            checks.append(
                CitationBasisCheck(
                    rule_id=b.rule_id,
                    state=BASIS_TEXT_CORRECTED,
                    reusable=False,
                    reason_codes=_dedup(codes),
                    detail=(
                        f"条文 {b.rule_id} 的原文摘要与签发时不一致（疑似订正）："
                        f"签发 row_version={b.row_version} sha={b.raw_text_sha256[:12]}，"
                        f"现行 row_version={current.row_version} sha={current.raw_text_sha256[:12]}。"
                        "不得按原问题重新检索命中的订正后条文冒充原签发依据。"
                    ),
                    issued=b,
                    current=current,
                )
            )
            continue

        if (
            current.row_version != b.row_version
            or current.revision_number != b.revision_number
            or current.status != b.status
            or current.effective_from != b.effective_from
            or current.effective_to != b.effective_to
        ):
            checks.append(
                CitationBasisCheck(
                    rule_id=b.rule_id,
                    state=BASIS_VERSION_CHANGED,
                    reusable=False,
                    reason_codes=(RC_CITATION_VERSION_CHANGED,),
                    detail=(
                        f"条文 {b.rule_id} 的版本/状态/时效窗相对签发时发生变更"
                        f"（row_version {b.row_version} -> {current.row_version}）。"
                    ),
                    issued=b,
                    current=current,
                )
            )
            continue

        checks.append(
            CitationBasisCheck(
                rule_id=b.rule_id,
                state=BASIS_UNCHANGED,
                reusable=True,
                reason_codes=(RC_BASIS_UNCHANGED,),
                detail=f"条文 {b.rule_id} 的版本、时效窗与原文摘要均与原签发依据一致。",
                issued=b,
                current=current,
            )
        )
    return tuple(checks)


def build_conclusion(
    *,
    conclusion_id: str,
    session: RecheckSession,
    voucher_epoch_hashes: tuple[str, str],
    cited_rule_ids: Sequence[str],
    bindings: Sequence[CitationBasisBinding],
    supplements: Sequence[EvidenceSupplementRecord],
    current_states: Sequence[CitationBasisState],
    current_revision_epoch_hash: str,
    current_policy_epoch_hash: str,
    started_at_utc: str,
    concluded_at_utc: str,
    as_of_utc: str | None,
) -> VoucherRecheckConclusion:
    """Pure decision: merge per-citation checks with the mid-review epoch boundary rule."""
    issued_rev, issued_pol = voucher_epoch_hashes
    checks = evaluate_basis_checks(bindings, current_states, as_of_utc) if bindings else ()

    mid_revision_change = session.start_revision_epoch_hash != current_revision_epoch_hash
    mid_policy_change = session.start_policy_epoch_hash != current_policy_epoch_hash

    codes: list[str] = []
    if mid_revision_change:
        codes.append(RC_REVISION_EPOCH_CHANGED_DURING_REVIEW)
    if mid_policy_change:
        codes.append(RC_POLICY_EPOCH_CHANGED_DURING_REVIEW)
    for chk in checks:
        codes.extend(chk.reason_codes)
    if supplements:
        codes.append(RC_SUPPLEMENT_APPENDED_BASIS_FROZEN)

    if not cited_rule_ids:
        verdict = RECHECK_REQUIRED
        reusable = False
        valid = True
        detail = "凭证没有引用条文（OOD 拒识或空依据单），无原签发依据可沿用，交班须重新发起检索。"
    elif mid_revision_change or mid_policy_change:
        verdict = RECHECK_STALE_DURING_REVIEW
        reusable = False
        valid = False
        changed = []
        if mid_revision_change:
            changed.append("技规修订纪元")
        if mid_policy_change:
            changed.append("站段 ACL 策略纪元")
        detail = (
            f"复查开始（{session.started_at_utc}）至结论提交（{concluded_at_utc}）期间"
            f"{'、'.join(changed)}发生更新；本次复查结论按规约判定为过时无效，"
            "须以新纪元发起一次新的复查（新 recheck_id）。"
        )
    elif checks and all(chk.reusable for chk in checks):
        verdict = RECHECK_CARRY_FORWARD
        reusable = True
        valid = True
        detail = (
            f"凭证 {session.voucher_id} 引用的 {len(checks)} 条依据逐条文比对均与签发时一致，"
            "可在交班后直接沿用；晚到补证仅作留痕，不改变本裁决。"
        )
    elif not bindings:
        # Defensive path for vouchers written before citation bindings existed.
        epoch_drift = (
            issued_rev != current_revision_epoch_hash or issued_pol != current_policy_epoch_hash
        )
        if epoch_drift:
            codes.append(RC_LEGACY_VOUCHER_EPOCH_DRIFT)
            verdict = RECHECK_REQUIRED
            reusable = False
            valid = True
            detail = "历史凭证缺少逐条文绑定，且台账纪元已前进，保守判定需重新复查。"
        else:
            verdict = RECHECK_CARRY_FORWARD
            reusable = True
            valid = True
            detail = "历史凭证纪元哈希与当前一致，按纪元粒度判定可沿用。"
    else:
        verdict = RECHECK_REQUIRED
        reusable = False
        valid = True
        bad = [chk.rule_id for chk in checks if not chk.reusable]
        detail = f"原签发依据中 {len(bad)} 条已不可沿用：{bad}；须按现行规程重新检索核验并换据。"

    return VoucherRecheckConclusion(
        conclusion_id=conclusion_id,
        recheck_id=session.recheck_id,
        voucher_id=session.voucher_id,
        reviewer_id=session.reviewer_id,
        started_at_utc=started_at_utc,
        concluded_at_utc=concluded_at_utc,
        verdict=verdict,
        reusable=reusable,
        valid=valid,
        reason_codes=_dedup(codes),
        issued_revision_epoch_hash=issued_rev,
        start_revision_epoch_hash=session.start_revision_epoch_hash,
        concluded_revision_epoch_hash=current_revision_epoch_hash,
        issued_policy_epoch_hash=issued_pol,
        start_policy_epoch_hash=session.start_policy_epoch_hash,
        concluded_policy_epoch_hash=current_policy_epoch_hash,
        basis_checks=checks,
        supplement_ids=tuple(s.supplement_id for s in supplements),
        detail=detail,
    )


def adjudicate_read_state(
    conclusion: VoucherRecheckConclusion,
    bindings: Sequence[CitationBasisBinding],
    current_states: Sequence[CitationBasisState],
    as_of_utc: str | None,
) -> RecheckConclusionReadState:
    """Re-project a stored conclusion against the live basis (read-back freshness)."""
    live_checks = evaluate_basis_checks(bindings, current_states, as_of_utc) if bindings else conclusion.basis_checks
    live_all_reusable = bool(live_checks) and all(chk.reusable for chk in live_checks)
    live_verdict = RECHECK_CARRY_FORWARD if live_all_reusable else RECHECK_REQUIRED

    codes = list(conclusion.reason_codes)
    if not conclusion.valid:
        # A conclusion born across an epoch boundary (or otherwise invalid) stays invalid.
        return RecheckConclusionReadState(
            conclusion=conclusion,
            currently_valid=False,
            effective_verdict=conclusion.verdict,
            reason_codes=_dedup(codes),
            basis_checks=live_checks,
        )

    if conclusion.verdict == RECHECK_CARRY_FORWARD and live_verdict != RECHECK_CARRY_FORWARD:
        codes.append(RC_CONCLUSION_SUPERSEDED_AFTER_UPDATE)
        codes.extend(code for chk in live_checks for code in chk.reason_codes)
        return RecheckConclusionReadState(
            conclusion=conclusion,
            currently_valid=False,
            effective_verdict=RECHECK_REQUIRED,
            reason_codes=_dedup(codes),
            basis_checks=live_checks,
        )

    if conclusion.verdict == RECHECK_REQUIRED:
        codes.extend(code for chk in live_checks for code in chk.reason_codes)
        return RecheckConclusionReadState(
            conclusion=conclusion,
            currently_valid=True,
            effective_verdict=RECHECK_REQUIRED,
            reason_codes=_dedup(codes),
            basis_checks=live_checks,
        )

    return RecheckConclusionReadState(
        conclusion=conclusion,
        currently_valid=True,
        effective_verdict=conclusion.verdict,
        reason_codes=_dedup(codes),
        basis_checks=live_checks,
    )


def build_readback(
    voucher_id: str,
    current_revision_epoch_hash: str,
    current_policy_epoch_hash: str,
    bindings: Sequence[CitationBasisBinding],
    supplements: Sequence[EvidenceSupplementRecord],
    conclusions: Sequence[VoucherRecheckConclusion],
    current_states: Sequence[CitationBasisState],
    as_of_utc: str | None,
) -> VoucherRecheckReadback:
    """Assemble the voucher read model: live carry-forward answer + every conclusion state."""
    live_checks = evaluate_basis_checks(bindings, current_states, as_of_utc) if bindings else ()
    carry_allowed = bool(live_checks) and all(chk.reusable for chk in live_checks)
    effective_verdict = RECHECK_CARRY_FORWARD if carry_allowed else RECHECK_REQUIRED
    live_codes = tuple(code for chk in live_checks for code in chk.reason_codes)

    states = tuple(
        adjudicate_read_state(c, bindings, current_states, as_of_utc) for c in conclusions
    )
    return VoucherRecheckReadback(
        voucher_id=voucher_id,
        current_revision_epoch_hash=current_revision_epoch_hash,
        current_policy_epoch_hash=current_policy_epoch_hash,
        carry_forward_allowed=carry_allowed,
        effective_verdict=effective_verdict,
        reason_codes=_dedup(live_codes),
        basis_checks=live_checks,
        supplements=tuple(supplements),
        conclusion_states=states,
    )


# ---------------------------------------------------------------------------
# Conclusion persistence (one row per recheck_id -> retry idempotency)
# ---------------------------------------------------------------------------


def _check_to_json(check: CitationBasisCheck) -> dict:
    return {
        "rule_id": check.rule_id,
        "state": check.state,
        "reusable": check.reusable,
        "reason_codes": list(check.reason_codes),
        "detail": check.detail,
        "issued": None
        if check.issued is None
        else {
            "voucher_id": check.issued.voucher_id,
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


def _check_from_json(data: dict) -> CitationBasisCheck:
    issued_data = data.get("issued")
    issued = None
    if issued_data:
        issued = CitationBasisBinding(**issued_data)
    current_data = data.get("current")
    current = None if not current_data else CitationBasisState(**current_data)
    return CitationBasisCheck(
        rule_id=data["rule_id"],
        state=data["state"],
        reusable=bool(data["reusable"]),
        reason_codes=tuple(data.get("reason_codes", ())),
        detail=data.get("detail", ""),
        issued=issued,
        current=current,
    )


def insert_recheck_conclusion(db_path: Path, conclusion: VoucherRecheckConclusion) -> bool:
    """Insert a conclusion. Returns True when inserted, False when recheck_id already exists."""
    conn = open_wal_sqlite(db_path)
    try:
        init_journal_schema(conn)
        conn.execute("BEGIN IMMEDIATE;")
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO voucher_recheck_conclusions (
                conclusion_id, recheck_id, voucher_id, reviewer_id, started_at_utc,
                concluded_at_utc, verdict, reusable, valid, reason_codes_json,
                issued_revision_epoch_hash, start_revision_epoch_hash,
                concluded_revision_epoch_hash, issued_policy_epoch_hash,
                start_policy_epoch_hash, concluded_policy_epoch_hash,
                basis_checks_json, supplement_ids_json, detail, created_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                conclusion.conclusion_id,
                conclusion.recheck_id,
                conclusion.voucher_id,
                conclusion.reviewer_id,
                conclusion.started_at_utc,
                conclusion.concluded_at_utc,
                conclusion.verdict,
                1 if conclusion.reusable else 0,
                1 if conclusion.valid else 0,
                json.dumps(list(conclusion.reason_codes), ensure_ascii=False),
                conclusion.issued_revision_epoch_hash,
                conclusion.start_revision_epoch_hash,
                conclusion.concluded_revision_epoch_hash,
                conclusion.issued_policy_epoch_hash,
                conclusion.start_policy_epoch_hash,
                conclusion.concluded_policy_epoch_hash,
                json.dumps([_check_to_json(c) for c in conclusion.basis_checks], ensure_ascii=False),
                json.dumps(list(conclusion.supplement_ids), ensure_ascii=False),
                conclusion.detail,
                utc_now_iso(),
            ),
        )
        inserted = cur.rowcount == 1
        conn.execute(
            "UPDATE voucher_recheck_sessions SET status = 'CONCLUDED', concluded_at_utc = ? WHERE recheck_id = ?",
            (conclusion.concluded_at_utc, conclusion.recheck_id),
        )
        conn.execute("COMMIT;")
        return inserted
    except Exception:
        conn.execute("ROLLBACK;")
        raise
    finally:
        conn.close()


def query_recheck_conclusions(
    db_path: Path, voucher_id: str | None = None, recheck_id: str | None = None
) -> tuple[VoucherRecheckConclusion, ...]:
    """Load conclusions ordered by conclusion time (and recheck id for determinism)."""
    conn = open_wal_sqlite(db_path)
    try:
        init_journal_schema(conn)
        sql = "SELECT * FROM voucher_recheck_conclusions WHERE 1=1"
        params: list[str] = []
        if voucher_id is not None:
            sql += " AND voucher_id = ?"
            params.append(voucher_id)
        if recheck_id is not None:
            sql += " AND recheck_id = ?"
            params.append(recheck_id)
        sql += " ORDER BY concluded_at_utc ASC, conclusion_id ASC"
        rows = conn.execute(sql, params).fetchall()
    finally:
        conn.close()
    return tuple(_conclusion_from_row(r) for r in rows)


def _conclusion_from_row(r: sqlite3.Row) -> VoucherRecheckConclusion:
    return VoucherRecheckConclusion(
        conclusion_id=r["conclusion_id"],
        recheck_id=r["recheck_id"],
        voucher_id=r["voucher_id"],
        reviewer_id=r["reviewer_id"],
        started_at_utc=r["started_at_utc"],
        concluded_at_utc=r["concluded_at_utc"],
        verdict=r["verdict"],
        reusable=bool(r["reusable"]),
        valid=bool(r["valid"]),
        reason_codes=tuple(json.loads(r["reason_codes_json"])),
        issued_revision_epoch_hash=r["issued_revision_epoch_hash"],
        start_revision_epoch_hash=r["start_revision_epoch_hash"],
        concluded_revision_epoch_hash=r["concluded_revision_epoch_hash"],
        issued_policy_epoch_hash=r["issued_policy_epoch_hash"],
        start_policy_epoch_hash=r["start_policy_epoch_hash"],
        concluded_policy_epoch_hash=r["concluded_policy_epoch_hash"],
        basis_checks=tuple(_check_from_json(d) for d in json.loads(r["basis_checks_json"])),
        supplement_ids=tuple(json.loads(r["supplement_ids_json"])),
        detail=r["detail"] or "",
    )
