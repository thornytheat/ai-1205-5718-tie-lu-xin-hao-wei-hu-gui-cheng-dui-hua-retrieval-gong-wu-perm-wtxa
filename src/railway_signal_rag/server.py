"""Pure stdlib ThreadingHTTPServer JSON API for railway_signal_rag."""

from __future__ import annotations

import argparse
import json
import os
from dataclasses import asdict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from .depot_acl_pruner import RuleClauseAccess
from .interlock_turn_parser import TurnUtterance
from .pipeline import SignalRagEngine
from .rail_rule_versioner import RuleMutationRequest

ROUTE_CATALOG: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "summary": "Liveness probe and current WAL epoch snapshot"},
    {"method": "GET", "path": "/routes", "summary": "Structured JSON API route catalog"},
    {"method": "GET", "path": "/api/v1/signal/journal", "summary": "List troubleshooting vouchers, invalidation events, recheck trail"},
    {"method": "POST", "path": "/api/v1/signal/query", "summary": "Execute multi-turn RAG troubleshooting query"},
    {"method": "POST", "path": "/api/v1/signal/acl/prune", "summary": "Preview pre-retrieval depot ACL pruning"},
    {"method": "POST", "path": "/api/v1/signal/rules/mutate", "summary": "Optimistic-locked rule abolition, correction, or ACL tightening"},
    {"method": "POST", "path": "/api/v1/signal/recheck", "summary": "Idempotent handover re-review of a voucher (recheck_id retry safe)"},
    {"method": "GET", "path": "/api/v1/signal/recheck", "summary": "Read back a voucher's recheck conclusions adjudicated against the live epoch"},
    {"method": "POST", "path": "/api/v1/signal/voucher-supplements", "summary": "Append late-arriving evidence without rewriting the issuance basis"},
    {"method": "POST", "path": "/api/v1/signal/handover-scenario", "summary": "Run issue -> correct regulation -> read back acceptance scenario on samples"},
    {"method": "POST", "path": "/api/v1/signal/degraded-check", "summary": "Execute degraded OOD/stale-version/revocation suite"},
)


class SignalRagHttpServer(ThreadingHTTPServer):
    """HTTP server carrying a shared SignalRagEngine instance."""

    def __init__(self, server_address: tuple[str, int], engine: SignalRagEngine) -> None:
        self.engine = engine
        super().__init__(server_address, SignalRagRequestHandler)


class SignalRagRequestHandler(BaseHTTPRequestHandler):
    """JSON-only HTTP request handler for railway signaling troubleshooting endpoints."""

    server: SignalRagHttpServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(self, status_code: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON request body must be an object.")
        return data

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        engine = self.server.engine
        if path == "/healthz":
            _, _, snapshot = engine.versioner.get_snapshot()
            self._send_json(
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "service": "railway_signal_rag",
                    "epoch_snapshot": asdict(snapshot),
                },
            )
            return

        if path == "/routes":
            self._send_json(HTTPStatus.OK, {"service": "railway_signal_rag", "routes": list(ROUTE_CATALOG)})
            return

        if path == "/api/v1/signal/journal":
            vouchers, invalidations = engine.journal.list_entries()
            rules, _, snapshot = engine.versioner.get_snapshot()
            abolished_ids = {r.rule_id for r in rules if r.status in {"ABOLISHED", "REVOKED", "SUPERSEDED"}}
            reconcile = engine.journal.reconcile(abolished_ids, snapshot.revision_epoch_hash)
            rechecks = [
                asdict(c)
                for v in vouchers
                for c in engine.journal.list_recheck_conclusions(v.voucher_id)
            ]
            supplements = [
                asdict(s)
                for v in vouchers
                for s in engine.journal.list_evidence_supplements(v.voucher_id)
            ]
            self._send_json(
                HTTPStatus.OK,
                {
                    "vouchers": [asdict(v) for v in vouchers],
                    "invalidations": [asdict(i) for i in invalidations],
                    "recheck_conclusions": rechecks,
                    "evidence_supplements": supplements,
                    "reconciliation": asdict(reconcile),
                },
            )
            return

        if path == "/api/v1/signal/recheck":
            query = parse_qs(urlparse(self.path).query)
            voucher_id = (query.get("voucher_id") or [None])[0]
            if not voucher_id:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": "ERR_VOUCHER_ID_REQUIRED", "detail": "Query parameter voucher_id is required."},
                )
                return
            try:
                readback = engine.read_voucher_recheck(voucher_id)
            except KeyError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "ERR_UNKNOWN_VOUCHER", "detail": str(exc)})
                return
            self._send_json(HTTPStatus.OK, readback)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "ERR_ROUTE_NOT_FOUND", "path": path})

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        engine = self.server.engine
        try:
            body = self._read_json_body()
        except (ValueError, json.JSONDecodeError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "ERR_INVALID_JSON", "detail": str(exc)})
            return

        if path == "/api/v1/signal/query":
            raw_turns = body.get("turns") or []
            if not isinstance(raw_turns, list) or not raw_turns:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "ERR_TURNS_REQUIRED"})
                return
            turns = [
                TurnUtterance(
                    turn_index=int(t.get("turn_index", idx)),
                    speaker=str(t.get("speaker", body.get("credential_id", "OP-BJN-101"))),
                    text=str(t.get("text", "")),
                )
                for idx, t in enumerate(raw_turns, start=1)
            ]
            cred_id = str(body.get("credential_id", "OP-BJN-101"))
            session_id = str(body.get("session_id", "HTTP-SESSION-1"))
            as_of = body.get("as_of_utc")
            try:
                result = engine.query_troubleshooting(session_id, turns, cred_id, as_of_utc=as_of)
            except KeyError as exc:
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "ERR_UNKNOWN_CREDENTIAL", "detail": str(exc)})
                return
            self._send_json(HTTPStatus.OK, result)
            return

        if path == "/api/v1/signal/acl/prune":
            cred_id = str(body.get("credential_id", "OP-BJN-101"))
            try:
                cred = engine.resolve_credential(cred_id)
            except KeyError as exc:
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "ERR_UNKNOWN_CREDENTIAL", "detail": str(exc)})
                return
            rules, _, _ = engine.versioner.get_snapshot()
            clauses = [
                RuleClauseAccess(
                    rule_id=r.rule_id,
                    bureau=r.bureau,
                    depot=r.depot,
                    line_code=r.line_code,
                    clearance_level=r.clearance_level,
                )
                for r in rules
            ]
            report = engine.acl_pruner.prune_clauses(cred, clauses)
            self._send_json(HTTPStatus.OK, asdict(report))
            return

        if path == "/api/v1/signal/rules/mutate":
            try:
                req = RuleMutationRequest(
                    target_kind=str(body["target_kind"]),
                    rule_id=str(body["rule_id"]),
                    expected_version=int(body["expected_version"]),
                    new_status=body.get("new_status"),
                    new_effective_to=body.get("new_effective_to"),
                    new_effect=body.get("new_effect"),
                    new_priority=int(body["new_priority"]) if body.get("new_priority") is not None else None,
                    new_max_clearance=body.get("new_max_clearance"),
                    new_raw_text=body.get("new_raw_text"),
                    new_title=body.get("new_title"),
                    reason=str(body.get("reason", "HTTP mutation")),
                    actor_id=str(body.get("actor_id", "SYSTEM_ADMIN")),
                )
            except (KeyError, TypeError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "ERR_INVALID_MUTATION_PAYLOAD", "detail": str(exc)})
                return
            outcome = engine.mutate_and_propagate(req)
            status = HTTPStatus.OK if outcome["accepted"] else HTTPStatus.CONFLICT
            self._send_json(status, outcome)
            return

        if path == "/api/v1/signal/recheck":
            voucher_id = str(body.get("voucher_id", ""))
            if not voucher_id:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "ERR_VOUCHER_ID_REQUIRED"})
                return
            try:
                result = engine.recheck_voucher(
                    voucher_id,
                    reviewer_id=str(body.get("reviewer_id", "OP-HANDOVER")),
                    recheck_id=body.get("recheck_id") or None,
                    as_of_utc=body.get("as_of_utc"),
                )
            except KeyError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "ERR_UNKNOWN_VOUCHER", "detail": str(exc)})
                return
            self._send_json(HTTPStatus.OK, result)
            return

        if path == "/api/v1/signal/voucher-supplements":
            voucher_id = str(body.get("voucher_id", ""))
            if not voucher_id:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "ERR_VOUCHER_ID_REQUIRED"})
                return
            try:
                record = engine.add_voucher_supplement(
                    voucher_id,
                    submitter_id=str(body.get("submitter_id", "OP-UNKNOWN")),
                    evidence_kind=str(body.get("evidence_kind", "GENERAL_EVIDENCE")),
                    title=str(body.get("title", "未命名补证")),
                    artifact_ref=body.get("artifact_ref"),
                    content_sha256=body.get("content_sha256"),
                    note=str(body.get("note", "")),
                    received_at_utc=body.get("received_at_utc"),
                )
            except KeyError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "ERR_UNKNOWN_VOUCHER", "detail": str(exc)})
                return
            self._send_json(HTTPStatus.CREATED, record)
            return

        if path == "/api/v1/signal/handover-scenario":
            self._send_json(HTTPStatus.OK, engine.run_handover_recheck_scenario())
            return

        if path == "/api/v1/signal/degraded-check":
            self._send_json(HTTPStatus.OK, engine.run_degraded_suite())
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "ERR_ROUTE_NOT_FOUND", "path": path})


def create_server(
    host: str = "0.0.0.0",
    port: int = 8000,
    project_root: str | Path | None = None,
    state_dir: str | Path | None = None,
) -> SignalRagHttpServer:
    """Create a configured SignalRagHttpServer instance."""
    engine = SignalRagEngine(project_root=project_root, state_dir=state_dir)
    return SignalRagHttpServer((host, port), engine)


def run_server(
    host: str = "0.0.0.0",
    port: int = 8000,
    project_root: str | Path | None = None,
    state_dir: str | Path | None = None,
) -> None:
    """Start blocking ThreadingHTTPServer until interrupted."""
    server = create_server(host=host, port=port, project_root=project_root, state_dir=state_dir)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def main() -> None:
    parser = argparse.ArgumentParser(description="railway_signal_rag HTTP JSON API server")
    parser.add_argument("--host", default=os.environ.get("SIGNAL_RAG_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("SIGNAL_RAG_PORT", "8000")))
    parser.add_argument("--project-root", default=None)
    parser.add_argument("--state-dir", default=None)
    args = parser.parse_args()
    run_server(host=args.host, port=args.port, project_root=args.project_root, state_dir=args.state_dir)


if __name__ == "__main__":
    main()
