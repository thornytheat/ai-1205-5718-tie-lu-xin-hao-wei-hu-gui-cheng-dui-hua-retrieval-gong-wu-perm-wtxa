"""End-to-end tests for the voucher handover re-review scenario and its HTTP/CLI surfaces."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from railway_signal_rag.cli import main as cli_main
from railway_signal_rag.pipeline import SignalRagEngine
from railway_signal_rag.server import create_server

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _read_response(resp) -> tuple[int, dict]:
    status = getattr(resp, "status", None) or getattr(resp, "code", None)
    return status, json.loads(resp.read().decode("utf-8"))


def _post_json(base: str, path: str, payload: dict, timeout: float = 10.0):
    req = urllib.request.Request(
        f"{base}{path}",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return _read_response(resp)
    except urllib.error.HTTPError as exc:
        return _read_response(exc)


def _get_json(base: str, path: str, timeout: float = 10.0):
    try:
        with urllib.request.urlopen(f"{base}{path}", timeout=timeout) as resp:
            return _read_response(resp)
    except urllib.error.HTTPError as exc:
        return _read_response(exc)


class TestHandoverRecheckScenario(unittest.TestCase):
    """The requested acceptance arc on shipped samples: issue -> correct -> read back."""

    def test_engine_scenario_all_ten_checks_pass(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            engine = SignalRagEngine(project_root=PROJECT_ROOT, state_dir=tmpdir)
            report = engine.run_handover_recheck_scenario()
            failed = [c for c in report["checks"] if not c["passed"]]
            self.assertEqual(failed, [], msg="; ".join(f"{c['name']}: {c['detail']}" for c in failed))
            self.assertTrue(report["scenario_passed"])

            vid = report["voucher"]["voucher_id"]
            self.assertIn("TG-ZPW2000A-2024-R2", report["voucher"]["cited_rule_ids"])
            self.assertEqual(report["voucher"]["target_rule_id"], "TG-ZPW2000A-2024-R2")

            # Original conclusion was carry-forward before the correction ...
            carry = report["carry_forward_conclusion"]
            self.assertEqual(carry["verdict"], "CARRY_FORWARD")
            self.assertTrue(carry["valid"])
            # ... its timeout retry returned the identical conclusion ...
            self.assertEqual(
                report["carry_retry_replay"]["conclusion_id"], carry["conclusion_id"]
            )
            self.assertTrue(report["carry_retry_replay"]["idempotent_replay"])
            # ... the mid-review conclusion born across the correction is invalid ...
            mid = report["mid_review_conclusion"]
            self.assertEqual(mid["verdict"], "STALE_DURING_REVIEW")
            self.assertFalse(mid["valid"])
            self.assertEqual(
                report["mid_retry_replay"]["conclusion_id"], mid["conclusion_id"]
            )
            # ... and the read-back after correction refuses carry for the corrected clause.
            rb = report["readback_after_correction"]
            self.assertFalse(rb["carry_forward_allowed"])
            self.assertEqual(rb["effective_verdict"], "RECHECK_REQUIRED")
            target = next(c for c in rb["basis_checks"] if c["rule_id"] == "TG-ZPW2000A-2024-R2")
            self.assertEqual(target["state"], "TEXT_CORRECTED")
            unchanged = [c for c in rb["basis_checks"] if c["rule_id"] != "TG-ZPW2000A-2024-R2"]
            self.assertTrue(all(c["state"] == "UNCHANGED" for c in unchanged))

            fresh = report["fresh_recheck_conclusion"]
            self.assertEqual(fresh["verdict"], "RECHECK_REQUIRED")
            # Exactly three review identities for this voucher: carry, mid, fresh.
            conclusions = engine.journal.list_recheck_conclusions(vid)
            self.assertEqual(len(conclusions), 3)
            # The supplement survived as an append-only record linked to the voucher.
            supplements = engine.journal.list_evidence_supplements(vid)
            self.assertEqual(len(supplements), 1)
            self.assertEqual(supplements[0].evidence_kind, "MONITOR_CURVE_EXPORT")

    def test_cli_handover_command_exits_zero_and_recheck_commands_work(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            rc = cli_main(["--project-root", str(PROJECT_ROOT), "--state-dir", tmpdir, "handover"])
            self.assertEqual(rc, 0)

            # A second engine instance over the same state dir can read the persisted trail.
            engine = SignalRagEngine(project_root=PROJECT_ROOT, state_dir=tmpdir)
            vouchers, _ = engine.journal.list_entries()
            self.assertTrue(vouchers)
            vid = vouchers[0].voucher_id
            out = engine.recheck_voucher(vid, recheck_id="CLI-RECHECK-1")
            self.assertIn(out["conclusion"]["verdict"], {"CARRY_FORWARD", "RECHECK_REQUIRED"})
            again = engine.recheck_voucher(vid, recheck_id="CLI-RECHECK-1")
            self.assertEqual(
                again["conclusion"]["conclusion_id"], out["conclusion"]["conclusion_id"]
            )
            supp = engine.add_voucher_supplement(
                vid, "OP-BJN-101", "NOTE", "CLI 补证", note="via engine facade"
            )
            self.assertEqual(supp["voucher_id"], vid)


class TestHandoverRecheckHttp(unittest.TestCase):
    """HTTP surface for recheck/readback/supplement and the scripted scenario endpoint."""

    def test_recheck_readback_supplement_and_scenario_routes(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            server = create_server(host="127.0.0.1", port=0, project_root=PROJECT_ROOT, state_dir=tmpdir)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{port}"

                status, scenario = _post_json(base, "/api/v1/signal/handover-scenario", {})
                self.assertEqual(status, 200)
                self.assertTrue(scenario["scenario_passed"])

                status, query = _post_json(
                    base,
                    "/api/v1/signal/query",
                    {
                        "session_id": "HTTP-RECHECK",
                        "credential_id": "OP-BJN-101",
                        "as_of_utc": "2026-06-15T09:30:00Z",
                        "turns": [{"turn_index": 1, "text": "ZPW-2000A 红光带 轨出1电压185mV"}],
                    },
                )
                self.assertEqual(status, 200)
                vid = query["voucher_id"]

                status, rc = _post_json(
                    base,
                    "/api/v1/signal/recheck",
                    {"voucher_id": vid, "recheck_id": "HTTP-RC-1", "reviewer_id": "OP-BJN-202"},
                )
                self.assertEqual(status, 200)
                self.assertEqual(rc["conclusion"]["verdict"], "CARRY_FORWARD")

                # Timeout retry over HTTP with the same recheck id is idempotent.
                status, rc_retry = _post_json(
                    base,
                    "/api/v1/signal/recheck",
                    {"voucher_id": vid, "recheck_id": "HTTP-RC-1", "reviewer_id": "OP-BJN-202"},
                )
                self.assertEqual(status, 200)
                self.assertEqual(rc_retry["conclusion"]["conclusion_id"], rc["conclusion"]["conclusion_id"])
                self.assertTrue(rc_retry["conclusion"]["idempotent_replay"])

                status, rb = _get_json(base, f"/api/v1/signal/recheck?voucher_id={vid}")
                self.assertEqual(status, 200)
                self.assertEqual(rb["effective_verdict"], "CARRY_FORWARD")
                self.assertTrue(rb["carry_forward_allowed"])

                status, supp = _post_json(
                    base,
                    "/api/v1/signal/voucher-supplements",
                    {"voucher_id": vid, "submitter_id": "OP-BJN-101",
                     "evidence_kind": "LOG_EXPORT", "title": "监测曲线补证"},
                )
                self.assertEqual(status, 201)
                self.assertEqual(supp["voucher_id"], vid)

                status, journal = _get_json(base, "/api/v1/signal/journal")
                self.assertEqual(status, 200)
                self.assertGreaterEqual(len(journal["recheck_conclusions"]), 2)
                self.assertGreaterEqual(len(journal["evidence_supplements"]), 1)
                self.assertTrue(journal["reconciliation"]["consistent"])

                status, missing = _get_json(base, "/api/v1/signal/recheck")
                self.assertEqual(status, 400)
                self.assertEqual(missing["error"], "ERR_VOUCHER_ID_REQUIRED")

                status, ghost = _post_json(
                    base, "/api/v1/signal/recheck", {"voucher_id": "VCH-GHOST"}
                )
                self.assertEqual(status, 404)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
