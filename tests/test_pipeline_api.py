"""Integration tests for snowgun_opt engine, HTTP router dispatch, rollback, and CLI."""

from __future__ import annotations

import io
import json
import threading
import unittest
from contextlib import redirect_stdout
from urllib.request import urlopen

from snowgun_opt.cli import main as snowgun_cli_main
from snowgun_opt.http_api import SnowgunRouter, make_snowgun_server
from snowgun_opt.pipeline import SnowgunOptimizationEngine


class TestSnowgunPipelineApi(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = SnowgunOptimizationEngine(store_path=":memory:")
        self.router = SnowgunRouter(self.engine)

    def tearDown(self) -> None:
        self.engine.shutdown()

    def test_health_and_routes_listing(self) -> None:
        s1, b1 = self.router.dispatch("GET", "/healthz")
        self.assertEqual(s1, 200)
        self.assertTrue(b1["ok"])

        s2, b2 = self.router.dispatch("GET", "/routes")
        self.assertEqual(s2, 200)
        paths = {ep["path"] for ep in b2["endpoints"]}
        self.assertIn("/api/nozzle/rank", paths)
        self.assertIn("/api/nozzle/rollback", paths)
        self.assertIn("/api/nozzle/parity", paths)

    def test_idempotent_rank_and_optimistic_lock_prevents_dirty_bleed(self) -> None:
        body = json.dumps({"batch_span": 3, "idem_key": "k-first", "expected_epoch": 0}).encode("utf-8")
        c1, r1 = self.router.dispatch("POST", "/api/nozzle/rank", body)
        c2, r2 = self.router.dispatch("POST", "/api/nozzle/rank", body)
        self.assertEqual(c1, 200)
        self.assertEqual(c2, 200)
        self.assertFalse(r1["was_cached"])
        self.assertTrue(r2["was_cached"])
        self.assertEqual(r1["updated_coeffs"], r2["updated_coeffs"])

        # Conflicting write with stale expected_epoch=0 must return 409 AND not mutate state
        bad_body = json.dumps({"batch_span": 3, "idem_key": "k-conflict", "expected_epoch": 0}).encode("utf-8")
        c_err, r_err = self.router.dispatch("POST", "/api/nozzle/rank", bad_body)
        self.assertEqual(c_err, 409)
        self.assertEqual(r_err["code"], "epoch_conflict")
        _, st = self.router.dispatch("GET", "/api/nozzle/state")
        self.assertEqual(st["active_epoch"], 1)

    def test_rollback_endpoint_rewinds_and_policy_switch_works(self) -> None:
        self.router.dispatch("POST", "/api/nozzle/rank", json.dumps({"idem_key": "ep-1"}).encode("utf-8"))
        self.router.dispatch("POST", "/api/nozzle/rank", json.dumps({"idem_key": "ep-2"}).encode("utf-8"))

        c_rb, b_rb = self.router.dispatch(
            "POST", "/api/nozzle/rollback", json.dumps({"target_epoch": 1, "reason_note": "test_rewind"}).encode("utf-8")
        )
        self.assertEqual(c_rb, 200)
        self.assertEqual(b_rb["active_epoch"], 1)
        self.assertEqual(b_rb["buffered_guns"], 0)

        c_pol, b_pol = self.router.dispatch(
            "POST", "/api/nozzle/policy", json.dumps({"policy_gen": "alpine-gen2"}).encode("utf-8")
        )
        self.assertEqual(c_pol, 200)
        self.assertEqual(b_pol["policy_gen"], "alpine-gen2")

    def test_parity_endpoint_reports_exact_match(self) -> None:
        code, body = self.router.dispatch("POST", "/api/nozzle/parity", b'{"batch_span": 2}')
        self.assertEqual(code, 200)
        self.assertTrue(body["exact_match"])
        self.assertEqual(body["max_tick_delta"], 0)

    def test_ephemeral_server_socket_smoke(self) -> None:
        httpd = make_snowgun_server(self.engine, bind_host="127.0.0.1", bind_port=0)
        port = httpd.server_address[1]
        worker = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        worker.start()
        try:
            with urlopen(f"http://127.0.0.1:{port}/healthz", timeout=2) as res:
                data = json.loads(res.read().decode("utf-8"))
                self.assertEqual(res.status, 200)
                self.assertEqual(data["module"], "snowgun_opt")
        finally:
            httpd.shutdown()
            httpd.server_close()
            worker.join(timeout=2)

    def test_cli_subcommands_demo_bench_fault_replay(self) -> None:
        for argv in (["--state-db", ":memory:", "demo"], ["--state-db", ":memory:", "bench", "--items", "60", "--batches", "4"], ["--state-db", ":memory:", "fault-replay"]):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = snowgun_cli_main(argv)
            self.assertEqual(rc, 0)
            obj = json.loads(buf.getvalue())
            self.assertEqual(obj["action"], argv[2])


if __name__ == "__main__":
    unittest.main()
