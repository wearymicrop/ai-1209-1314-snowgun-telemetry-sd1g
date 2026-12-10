"""CLI tool for snowgun nozzle optimization demo, O(N) benchmark, fault replay, and HTTP serving."""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict
from typing import Sequence

from snowgun_opt.config_reconcile import ConfigReconciler
from snowgun_opt.http_api import make_snowgun_server
from snowgun_opt.pipeline import SnowgunOptimizationEngine


class SnowgunCliRunner:
    """Encapsulates CLI argument parsing and subcommand execution for snowgun_opt."""

    def build_arg_parser(self) -> argparse.ArgumentParser:
        root = argparse.ArgumentParser(
            prog="snowgun_opt.cli",
            description="Alpine snowmaking nozzle atomization config optimization CLI",
        )
        root.add_argument(
            "--state-db",
            default=os.environ.get("SNOWGUN_STATE_DB", ":memory:"),
            help="SQLite WAL file path or :memory:",
        )
        cmds = root.add_subparsers(dest="action", required=True)

        c_demo = cmds.add_parser("demo", help="Run fixed-point snowgun nozzle ranking demo")
        c_demo.add_argument("--batch-span", type=int, default=3, help="Micro-batch size")
        c_demo.add_argument("--policy-gen", default=None, help="Policy generation override")

        c_bench = cmds.add_parser("bench", help="Benchmark O(N) fixed-point throughput and heap memory")
        c_bench.add_argument("--items", type=int, default=400, help="Synthetic snowgun records")
        c_bench.add_argument("--batches", type=int, default=8, help="Chunk count")

        c_fault = cmds.add_parser("fault-replay", help="Replay five-mode invariance, extreme scales, and rewind")
        c_fault.add_argument("--policy-gen", default=None, help="Policy generation override")

        c_serve = cmds.add_parser("serve", help="Run stdlib ThreadingHTTPServer API")
        c_serve.add_argument("--host", default="0.0.0.0", help="Server bind address")
        c_serve.add_argument("--port", type=int, default=8000, help="Server bind port")
        return root

    def run(self, argv: Sequence[str] | None = None) -> int:
        ns = self.build_arg_parser().parse_args(argv)
        store_path = ":memory:" if ns.action == "fault-replay" else ns.state_db
        engine = SnowgunOptimizationEngine(store_path=store_path)
        try:
            if ns.action == "serve":
                httpd = make_snowgun_server(engine, bind_host=ns.host, bind_port=ns.port)
                info = {
                    "action": "serve",
                    "bind": f"http://{ns.host}:{ns.port}",
                    "policy_gen": engine.active_generation.policy_gen,
                    "journal_mode": engine.store.active_journal_mode(),
                }
                print(json.dumps(info, ensure_ascii=False), flush=True)
                try:
                    httpd.serve_forever()
                except KeyboardInterrupt:
                    pass
                finally:
                    httpd.server_close()
                return 0

            if ns.action == "demo":
                if ns.policy_gen:
                    engine.activate_generation(ns.policy_gen)
                records = engine.load_fixture_telemetry()
                out = {
                    "action": "demo",
                    "result": engine.optimize_stream(records, batch_span=ns.batch_span, idem_key="cli-demo-key"),
                    "state": engine.state_overview(),
                }
            elif ns.action == "bench":
                reconciler = ConfigReconciler(engine.active_generation)
                stats = reconciler.run_throughput_bench(item_count=ns.items, chunk_count=ns.batches)
                out = {"action": "bench", "stats": asdict(stats)}
            elif ns.action == "fault-replay":
                if ns.policy_gen:
                    engine.activate_generation(ns.policy_gen)
                out = {"action": "fault-replay", "audit": engine.run_fault_replay()}
            else:
                raise ValueError(f"Unsupported action: {ns.action}")

            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0
        finally:
            engine.shutdown()


def main(argv: Sequence[str] | None = None) -> int:
    return SnowgunCliRunner().run(argv)


if __name__ == "__main__":
    sys.exit(main())
