"""Compatibility entry point for voucher re-review logic.

The canonical implementation lives in :mod:`railway_signal_rag.signal_rag_journal.voucher_recheck`;
this module re-exports its public surface so integrations can import either name.
"""

from __future__ import annotations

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
    RECHECK_NO_CONCLUSION,
    RECHECK_REQUIRED,
    RECHECK_STALE_DURING_REVIEW,
    RecheckConclusionReadState,
    RecheckSession,
    VoucherRecheckConclusion,
    VoucherRecheckReadback,
)
from .voucher_recheck import (
    begin_recheck_session,
    build_conclusion,
    build_readback,
    evaluate_basis_checks,
    insert_recheck_conclusion,
    insert_supplement,
    insert_citation_bindings,
    query_recheck_conclusions,
    query_supplements,
    query_citation_bindings,
    adjudicate_read_state,
)

__all__ = [
    "CitationBasisBinding",
    "CitationBasisCheck",
    "CitationBasisState",
    "EvidenceSupplementRecord",
    "RecheckSession",
    "RecheckConclusionReadState",
    "VoucherRecheckConclusion",
    "VoucherRecheckReadback",
    "RECHECK_CARRY_FORWARD",
    "RECHECK_REQUIRED",
    "RECHECK_STALE_DURING_REVIEW",
    "RECHECK_NO_CONCLUSION",
    "BASIS_UNCHANGED",
    "BASIS_TEXT_CORRECTED",
    "BASIS_VERSION_CHANGED",
    "BASIS_ABOLISHED",
    "BASIS_WINDOW_CLOSED",
    "BASIS_MISSING",
    "begin_recheck_session",
    "build_conclusion",
    "build_readback",
    "evaluate_basis_checks",
    "adjudicate_read_state",
    "insert_recheck_conclusion",
    "insert_supplement",
    "insert_citation_bindings",
    "query_recheck_conclusions",
    "query_supplements",
    "query_citation_bindings",
]
