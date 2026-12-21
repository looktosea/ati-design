import json
import sqlite3
import tempfile
import threading
import unittest
from datetime import date
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.request import urlopen

from ati.watchlist import dashboard_data, save_run
from ati.web import demo_dashboard, make_handler, read_dashboard


def picks(*codes):
    return {"candidates": [
        {"security_id": code, "name": f"示例 {code}", "gates": {"ignored": "evidence"}}
        for code in codes
    ]}


def result(**overrides):
    return {
        "quality": {"status": "VALID", "raw": "ignored"},
        "data_snapshot_id": "snapshot-reference",
        "strategies": {**{key: picks() for key in ("TR", "BR", "OR", "DV")}, **overrides},
    }


class RecommendationTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.conn.executescript(Path("migrations/011_watchlist.sql").read_text())

    def save(self, day, data, *, hour="14:50", mode="LIVE"):
        stamp = f"{day}T{hour}:00+08:00"
        return save_run(self.conn, data, decision_cutoff=stamp, published_at=stamp, mode=mode)

    def test_limits_deduplicates_and_ignores_replayed_runs(self):
        publication = self.save("2026-12-18", result(
            TR=picks("A", "A", "B", "C", "D"),
            BR=picks("A", "E", "F", "G"),
            OR={"status": "BLOCKED", **picks("H")},
            DV=picks("I"),
        ))
        self.assertEqual(
            self.save("2026-12-18", result(TR=picks("changed"))), publication
        )
        self.assertEqual(len(publication["candidates"]), 6)
        self.assertEqual(publication["candidates"][0]["strategy_ids"], ["TR", "BR"])
        self.assertEqual(publication["quality"], {"status": "VALID"})
        self.assertNotIn("gates", publication["candidates"][0])
        self.save("2026-12-18", result(TR=picks("replay")), hour="14:55", mode="REPLAY")
        today = dashboard_data(self.conn, as_of="2026-12-18")
        self.assertEqual(today["cutoff"], publication["decision_cutoff"])
        self.assertEqual(today["strategies"]["OR"]["status"], "BLOCKED")
        self.assertEqual({row["security_id"] for row in today["watchlist"]},
                         {"A", "B", "C", "E", "F", "I"})
        weekend = dashboard_data(self.conn, as_of="2026-12-19")
        self.assertEqual(weekend["status"], "NO_RUN")
        self.assertIsNone(weekend["cutoff"])
        self.assertEqual(weekend["watchlist"], today["watchlist"])

    def test_keeps_compact_quality_and_route_reasons(self):
        data = result(
            TR={"status": "PAUSED", "reason": "当前市场状态限制参与", **picks("A")},
            BR={"route": "OBSERVE", "reason": "当前市场状态限制参与", **picks("B")},
        )
        data["quality"].update(reasons=["EXAMPLE"], universe_size=100, daily_ready_count=95,
                               minimum_coverage=0.9)
        data["source_batch_ids"] = ["source-2", "source-1"]
        publication = self.save("2026-12-18", data)
        self.assertEqual(publication["quality"], {"status": "VALID", "reasons": ["EXAMPLE"],
                         "universe_size": 100, "daily_ready_count": 95, "minimum_coverage": 0.9})
        self.assertNotIn("source_batch_ids", publication)
        self.assertEqual(len(publication["provenance_hash"]), 64)
        self.assertEqual(publication["candidates"], [])
        self.assertEqual(publication["strategies"]["TR"],
                         {"status": "PAUSED", "reason": "当前市场状态限制参与", "candidates": []})
        self.assertEqual(publication["strategies"]["BR"]["status"], "OBSERVE")

    def test_rejects_replay_scope_collision(self):
        first = {**result(TR=picks("A")), "scope_id": "first"}
        second = {**result(TR=picks("B")), "scope_id": "second"}
        publication = self.save("2026-12-18", first, mode="REPLAY")
        with self.assertRaisesRegex(ValueError, "another scope"):
            self.save("2026-12-18", second, mode="REPLAY")
        self.assertEqual(self.save("2026-12-18", first, mode="REPLAY"), publication)
        self.assertEqual(self.save("2026-12-18", second, mode="LIVE")["scope_id"], "second")

    def test_uses_latest_live_result_and_filters_future_publication(self):
        self.save("2026-12-18", result(TR=picks("A")), hour="14:40")
        save_run(self.conn, {"quality": {"status": "UNVERIFIED"}},
                 decision_cutoff="2026-12-18T14:45+08:00",
                 published_at="2026-12-18T14:48+08:00")
        self.assertEqual(dashboard_data(self.conn, as_of="2026-12-18T14:47+08:00")["status"],
                         "VALID")
        blocked = dashboard_data(self.conn, as_of="2026-12-18")
        self.assertEqual(blocked["status"], "BLOCKED")
        self.assertTrue(all(row["status"] == "BLOCKED" for row in blocked["strategies"].values()))
        self.assertEqual([row["security_id"] for row in blocked["watchlist"]], ["A"])
        self.save("2026-12-18", result())
        self.assertEqual(dashboard_data(self.conn, as_of="2026-12-18")["status"], "NO_CANDIDATE")

    def test_observations_expire_and_reenter_in_event_order(self):
        self.save("2026-12-29", result(BR=picks("A")))
        self.save("2026-12-01", result(TR=picks("A")))
        prior = dashboard_data(self.conn, as_of="2026-12-30")["watchlist"][0]
        self.assertEqual((prior["first_seen"], prior["last_seen"], prior["expires_on"]),
                         ("2026-12-01", "2026-12-29", "2026-12-31"))
        self.assertEqual(prior["strategy_ids"], ["TR", "BR"])
        self.assertEqual(dashboard_data(self.conn, as_of="2026-12-31")["watchlist"], [])
        self.save("2026-12-31", result(DV=picks("A")))
        new = dashboard_data(self.conn, as_of="2026-12-31")["watchlist"][0]
        self.assertEqual((new["first_seen"], new["expires_on"]), ("2026-12-31", "2027-01-30"))
        self.assertEqual(new["strategy_ids"], ["DV"])

    def test_read_only_for_absent_and_legacy_databases(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "old.sqlite"
            uri = f"sqlite:///{path}"
            self.assertEqual(read_dashboard(uri)["status"], "NO_RUN")
            self.assertFalse(path.exists())
            with sqlite3.connect(path) as legacy:
                legacy.execute("CREATE TABLE signal_snapshot(id TEXT PRIMARY KEY)")
            before = path.read_bytes()
            self.assertEqual(read_dashboard(uri)["status"], "NO_RUN")
            self.assertEqual(path.read_bytes(), before)

    def test_reads_stored_recommendation_in_read_only_workbench(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "recommendations.sqlite"
            with sqlite3.connect(path) as conn:
                conn.executescript(Path("migrations/011_watchlist.sql").read_text())
                save_run(conn, result(BR=picks("A")),
                         decision_cutoff="2026-12-18T14:45+08:00",
                         published_at="2026-12-18T14:46+08:00")
            before = path.read_bytes()
            dashboard = read_dashboard(f"sqlite:///{path}", as_of="2026-12-18")
            self.assertEqual(dashboard["strategies"]["BR"]["candidates"][0]["security_id"], "A")
            self.assertEqual(dashboard["watchlist"][0]["strategy_ids"], ["BR"])
            self.assertEqual(path.read_bytes(), before)

    def test_demo_http_serves_only_current_workbench(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(demo_payload=demo_dashboard()))
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}"
        with urlopen(f"{url}/", timeout=3) as response:
            html = response.read().decode()
        self.assertIn("今日推荐", html)
        self.assertIn("观察库", html)
        self.assertNotIn("信号复盘", html)
        with urlopen(f"{url}/api/dashboard", timeout=3) as response:
            payload = json.load(response)
        self.assertEqual(set(payload["strategies"]), {"TR", "BR", "OR", "DV"})
        self.assertEqual({row["status"] for row in payload["strategies"].values()},
                         {"VALID", "NO_CANDIDATE", "BLOCKED"})
        self.assertEqual(len({row["security_id"] for row in payload["watchlist"]}),
                         len(payload["watchlist"]))
        for row in payload["watchlist"]:
            self.assertEqual((date.fromisoformat(row["expires_on"]) -
                              date.fromisoformat(row["first_seen"])).days, 30)


if __name__ == "__main__":
    unittest.main()
