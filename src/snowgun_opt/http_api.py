"""Stdlib ThreadingHTTPServer API router for alpine snowgun nozzle optimization."""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

from snowgun_opt.config_reconcile import ConfigReconciler
from snowgun_opt.pipeline import SnowgunOptimizationEngine
from snowgun_opt.resort_store import OptimisticVersionMismatch
from snowgun_opt.spray_accum import PolicyEpochError


class SnowgunRouter:
    """Method-based HTTP request router with direct in-process dispatch support."""

    ROUTE_SPEC: tuple[tuple[str, str, str], ...] = (
        ("GET", "/healthz", "handle_health"),
        ("GET", "/routes", "handle_routes"),
        ("GET", "/api/nozzle/state", "handle_state"),
        ("POST", "/api/nozzle/rank", "handle_rank"),
        ("POST", "/api/nozzle/rollback", "handle_rollback"),
        ("POST", "/api/nozzle/policy", "handle_policy"),
        ("POST", "/api/nozzle/parity", "handle_parity"),
    )

    def __init__(self, engine: SnowgunOptimizationEngine) -> None:
        self._engine = engine
        self._lookup = {(verb, path): name for verb, path, name in self.ROUTE_SPEC}

    def dispatch(
        self,
        http_method: str,
        url_path: str,
        raw_body: bytes = b"",
    ) -> tuple[int, dict[str, Any]]:
        """Invoke a route handler directly in memory and return (status_code, json_dict)."""
        clean_path = urlsplit(url_path).path
        verb = http_method.strip().upper()
        fn_name = self._lookup.get((verb, clean_path))
        if fn_name is None:
            return 404, {"code": "not_found", "verb": verb, "endpoint": clean_path}

        body_obj: dict[str, Any] = {}
        if raw_body:
            try:
                parsed = json.loads(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                return 400, {"code": "malformed_json", "message": str(exc)}
            if not isinstance(parsed, dict):
                return 400, {"code": "body_not_object"}
            body_obj = parsed

        handler = getattr(self, fn_name)
        try:
            return handler(body_obj)
        except OptimisticVersionMismatch as exc:
            return 409, {"code": "epoch_conflict", "message": str(exc)}
        except (PolicyEpochError, KeyError, ValueError) as exc:
            return 400, {"code": "invalid_request", "message": str(exc)}

    def handle_health(self, _body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return 200, {
            "ok": True,
            "module": "snowgun_opt",
            "policy_gen": self._engine.active_generation.policy_gen,
        }

    def handle_routes(self, _body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return 200, {
            "endpoints": [{"verb": v, "path": p} for v, p, _ in self.ROUTE_SPEC],
        }

    def handle_state(self, _body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return 200, self._engine.state_overview()

    def handle_rank(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        telemetry = body.get("telemetry")
        if telemetry is None:
            telemetry = self._engine.load_fixture_telemetry()
        if not isinstance(telemetry, list):
            raise ValueError("telemetry field must be a list")
        span = int(body.get("batch_span", 3))
        idem_key = body.get("idem_key")
        exp_ep = body.get("expected_epoch")
        res = self._engine.optimize_stream(
            telemetry_items=telemetry,
            batch_span=span,
            idem_key=str(idem_key) if idem_key else None,
            expected_epoch=int(exp_ep) if exp_ep is not None else None,
        )
        return 200, res

    def handle_rollback(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if "target_epoch" not in body:
            raise ValueError("target_epoch is required")
        target_ep = int(body["target_epoch"])
        note = str(body.get("reason_note") or "api_rewind")
        return 200, self._engine.rollback_epoch(target_ep, note)

    def handle_policy(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        gen = str(body.get("policy_gen") or "").strip()
        if not gen:
            raise ValueError("policy_gen is required")
        return 200, self._engine.activate_generation(gen)

    def handle_parity(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        telemetry = body.get("telemetry")
        if telemetry is None:
            telemetry = self._engine.load_fixture_telemetry()
        span = int(body.get("batch_span", 3))
        reconciler = ConfigReconciler(self._engine.active_generation)
        summary = reconciler.verify_five_modes(telemetry, batch_span=span)
        return 200, {
            "policy_gen": summary.policy_gen,
            "exact_match": summary.exact_match,
            "ranking_match": summary.ranking_match,
            "max_tick_delta": summary.max_tick_delta,
            "max_coeff_tick_delta": summary.max_coeff_tick_delta,
            "modes_checked": [s.mode_tag for s in summary.signatures],
        }


def make_snowgun_server(
    engine: SnowgunOptimizationEngine,
    bind_host: str = "127.0.0.1",
    bind_port: int = 8000,
) -> ThreadingHTTPServer:
    """Instantiate a ThreadingHTTPServer wired to SnowgunRouter."""
    router = SnowgunRouter(engine)

    class _SnowgunHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self._serve("GET")

        def do_POST(self) -> None:
            self._serve("POST")

        def _serve(self, verb: str) -> None:
            size = int(self.headers.get("Content-Length", "0") or "0")
            raw = self.rfile.read(size) if size > 0 else b""
            code, obj = router.dispatch(verb, self.path, raw)
            blob = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(blob)))
            self.end_headers()
            self.wfile.write(blob)

        def log_message(self, fmt: str, *args: Any) -> None:
            return

    httpd = ThreadingHTTPServer((bind_host, bind_port), _SnowgunHandler)
    httpd.router = router  # type: ignore[attr-defined]
    return httpd
