import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import market_db  # noqa: E402

TZ = ZoneInfo("Asia/Shanghai")


def _sample_items(latest_dt: str = "2026-12-11 10:00:00", div_price: float = 2.0, chaos_price: float = 400.0):
    return {
        "divine orb": {
            "item_name": "神圣石",
            "engname": "Divine Orb",
            "_cat": "通货仓库",
            "currency_unit": "e",
            "buy_avg": 800.0 if div_price else 0.0,
            "sell_avg": 780.0 if div_price else 0.0,
            "buy_avg_ratio": 1.5,
            "latest_datetime": latest_dt,
            "anomaly_count": 0,
        },
        "chaos orb": {
            "item_name": "混沌石",
            "engname": "Chaos Orb",
            "_cat": "通货仓库",
            "currency_unit": "e",
            "buy_avg": chaos_price,
            "sell_avg": chaos_price * 0.98 if chaos_price else 0.0,
            "buy_avg_ratio": 0.0,
            "latest_datetime": latest_dt,
        },
        "exalted orb": {
            "item_name": "崇高石",
            "engname": "Exalted Orb",
            "_cat": "通货仓库",
            "currency_unit": "e",
            "buy_avg": 1.0,
            "sell_avg": 1.0,
            "latest_datetime": latest_dt,
        },
    }


def _sample_anchors(div_c: float = 2.0, base_c: float = 0.0025):
    return {
        "divine_in_chaos": div_c,
        "base_unit": "e",
        "base_in_chaos": base_c,
    }


class TestMarketDB(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "market.sqlite3"
        self.conn = market_db.connect(self.db_path)
        market_db.init_db(self.conn)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_schema_and_pragmas(self):
        tables = {
            r["name"]
            for r in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        self.assertTrue({"leagues", "snapshots", "snapshot_items", "schema_migrations"}.issubset(tables))
        jm = self.conn.execute("PRAGMA journal_mode;").fetchone()[0]
        fk = self.conn.execute("PRAGMA foreign_keys;").fetchone()[0]
        self.assertEqual(jm.lower(), "wal")
        self.assertEqual(fk, 1)

        leagues = {
            r["league_key"]
            for r in self.conn.execute("SELECT league_key FROM leagues").fetchall()
        }
        self.assertEqual(leagues, {"0.55", "1.0"})

    def test_resolve_league_time_windows(self):
        # 12.12 09:00 -> 0.55
        lg_old = market_db.resolve_league(
            self.conn, now=datetime(2026, 12, 12, 9, 0, tzinfo=TZ)
        )
        self.assertEqual(lg_old["league_key"], "0.55")

        # 12.12 12:00 -> 1.0 (boundary)
        lg_new_exact = market_db.resolve_league(
            self.conn, now=datetime(2026, 12, 12, 12, 0, tzinfo=TZ)
        )
        self.assertEqual(lg_new_exact["league_key"], "1.0")

        # 12.12 15:30 -> 1.0
        lg_new_after = market_db.resolve_league(
            self.conn, now=datetime(2026, 12, 12, 15, 30, tzinfo=TZ)
        )
        self.assertEqual(lg_new_after["league_key"], "1.0")

        # Before 2026-09-01 -> no match
        with self.assertRaises(market_db.MarketDBError):
            market_db.resolve_league(
                self.conn, now=datetime(2026, 8, 31, 23, 59, tzinfo=TZ)
            )

        # Explicit unknown league -> error
        with self.assertRaises(market_db.MarketDBError):
            market_db.resolve_league(self.conn, league="9.99")

    def test_timestamp_guardrail_block_and_allow(self):
        stale_items = _sample_items(latest_dt="2026-12-12 09:00:00")
        with self.assertRaises(market_db.StaleLeagueDataError):
            market_db.upsert_snapshot(
                self.conn,
                league_key="1.0",
                game="poe2",
                snap_date="2026-12-12",
                generated_at="2026-12-12T12:05:00+08:00",
                anchors=_sample_anchors(),
                items=stale_items,
                volumes={},
                allow_stale_league=False,
            )

        # Should succeed with allow_stale_league=True
        snap_id = market_db.upsert_snapshot(
            self.conn,
            league_key="1.0",
            game="poe2",
            snap_date="2026-12-12",
            generated_at="2026-12-12T12:05:00+08:00",
            anchors=_sample_anchors(),
            items=stale_items,
            volumes={},
            allow_stale_league=True,
        )
        self.assertGreater(snap_id, 0)

    def test_anchor_guardrail(self):
        bad_items = _sample_items(div_price=0.0)
        with self.assertRaises(market_db.AnchorIntegrityError):
            market_db.upsert_snapshot(
                self.conn,
                league_key="0.55",
                game="poe2",
                snap_date="2026-12-11",
                generated_at="2026-12-11T09:00:00+08:00",
                anchors=_sample_anchors(div_c=0.0),
                items=bad_items,
                volumes={},
            )

    def test_cross_league_isolation(self):
        market_db.upsert_snapshot(
            self.conn,
            league_key="0.55",
            game="poe2",
            snap_date="2026-12-11",
            generated_at="2026-12-11T09:00:00+08:00",
            anchors=_sample_anchors(div_c=2.0),
            items=_sample_items(latest_dt="2026-12-11 08:55:00"),
            volumes={"divine orb": {"buy_units": 10, "sell_units": 20, "sell_value": 100}},
        )
        market_db.upsert_snapshot(
            self.conn,
            league_key="1.0",
            game="poe2",
            snap_date="2026-12-12",
            generated_at="2026-12-12T13:00:00+08:00",
            anchors=_sample_anchors(div_c=5.0),
            items=_sample_items(latest_dt="2026-12-12 12:30:00"),
            volumes={},
        )

        # 1.0 must have 0 history before 2026-12-12 and never fall back to 0.55
        self.assertIsNone(
            market_db.get_latest_snapshot_before(
                self.conn, league_key="1.0", before_date="2026-12-12"
            )
        )
        self.assertEqual(
            market_db.load_history_snapshots(
                self.conn, league_key="1.0", before_date="2026-12-12", days=7
            ),
            {},
        )
        # 0.55 snapshot for 2026-12-12 does not exist
        self.assertIsNone(
            market_db.get_snapshot(self.conn, league_key="0.55", snap_date="2026-12-12")
        )
        # 1.0 snapshot has its own anchor
        snap_10 = market_db.get_snapshot(self.conn, league_key="1.0", snap_date="2026-12-12")
        self.assertEqual(snap_10["anchors"]["divine_in_chaos"], 5.0)

    def test_idempotent_import_json(self):
        json_dir = Path(self.tmp.name) / "json"
        json_dir.mkdir()
        for day, dt in [("2026-12-10", "2026-12-10 08:00:00"), ("2026-12-11", "2026-12-11 08:00:00")]:
            payload = {
                "generated_at": f"{day}T09:00:00",
                "game": "poe2",
                "anchors": _sample_anchors(),
                "items": _sample_items(latest_dt=dt),
                "volumes": {"divine orb": {"buy_units": 5, "sell_units": 5, "sell_value": 50}},
            }
            (json_dir / f"market-{day}.json").write_text(json.dumps(payload), encoding="utf-8")

        res1 = market_db.import_json_dir(self.conn, league_key="0.55", json_dir=json_dir)
        res2 = market_db.import_json_dir(self.conn, league_key="0.55", json_dir=json_dir)
        self.assertEqual(res1, {"files": 2, "items": 6})
        self.assertEqual(res2, {"files": 2, "items": 6})

        snap_cnt = self.conn.execute(
            "SELECT COUNT(*) FROM snapshots WHERE league_key='0.55'"
        ).fetchone()[0]
        item_cnt = self.conn.execute(
            "SELECT COUNT(*) FROM snapshot_items WHERE league_key='0.55'"
        ).fetchone()[0]
        self.assertEqual(snap_cnt, 2)
        self.assertEqual(item_cnt, 6)

    def test_backup_rolling_keep(self):
        bak_dir = Path(self.tmp.name) / "backups"
        for i in range(1, 10):
            market_db.backup_db(self.db_path, out_dir=bak_dir, keep=7, today=f"2026-12-0{i}")
        files = sorted(p.name for p in bak_dir.glob("market-*.sqlite3"))
        self.assertEqual(len(files), 7)
        self.assertEqual(files[0], "market-2026-12-03.sqlite3")
        self.assertEqual(files[-1], "market-2026-12-09.sqlite3")


if __name__ == "__main__":
    unittest.main()
