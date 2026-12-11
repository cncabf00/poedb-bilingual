#!/usr/bin/env python3
"""poedb-bilingual 行情快照本地 SQLite 存储与赛季隔离模块。

默认数据库路径：~/.openclaw/workspace/data/poedb-market/market.sqlite3
覆盖优先级：--db > 环境变量 POEDB_MARKET_DB > 默认路径
默认备份路径：~/.openclaw/workspace/backups/poedb-market/market-YYYY-MM-DD.sqlite3
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

TZ_SHANGHAI = ZoneInfo("Asia/Shanghai")

DEFAULT_DB_PATH = Path.home() / ".openclaw/workspace/data/poedb-market/market.sqlite3"
DEFAULT_BACKUP_DIR = Path.home() / ".openclaw/workspace/backups/poedb-market"

PRICE_FIELDS = ("buy_avg", "sell_avg", "latest_buy1", "latest_sell1")

KNOWN_ITEM_COLUMNS = {
    "item_name",
    "engname",
    "_cat",
    "currency_unit",
    "buy_avg",
    "sell_avg",
    "buy_avg_12h",
    "sell_avg_12h",
    "buy_avg_24h",
    "sell_avg_24h",
    "buy_avg_yesterday",
    "sell_avg_yesterday",
    "buy_avg_ratio",
    "sell_avg_ratio",
    "latest_buy1",
    "latest_sell1",
    "latest_datetime",
}

SEED_LEAGUES = (
    {
        "league_key": "0.55",
        "game": "poe2",
        "region": "cn",
        "display_name": "POE2 0.55",
        "ninja_league": None,
        "source_tag": "poecurrency.top",
        "starts_at": "2026-09-01T00:00:00+08:00",
        "ends_at": "2026-12-12T12:00:00+08:00",
        "is_active": 0,
        "notes": "POE2 国服 0.55 赛季（含 75 天历史归档）",
    },
    {
        "league_key": "1.0",
        "game": "poe2",
        "region": "cn",
        "display_name": "POE2 1.0",
        "ninja_league": None,
        "source_tag": "poecurrency.top",
        "starts_at": "2026-12-12T12:00:00+08:00",
        "ends_at": None,
        "is_active": 0,
        "notes": "POE2 国服 1.0 赛季（2026-12-12 12:00 开启）",
    },
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS leagues (
    league_key    TEXT PRIMARY KEY,
    game          TEXT NOT NULL CHECK (game IN ('poe1', 'poe2')),
    region        TEXT NOT NULL DEFAULT 'cn',
    display_name  TEXT NOT NULL,
    ninja_league  TEXT,
    source_tag    TEXT NOT NULL DEFAULT 'poecurrency.top',
    starts_at     TEXT NOT NULL,
    ends_at       TEXT,
    is_active     INTEGER NOT NULL DEFAULT 0 CHECK (is_active IN (0, 1)),
    notes         TEXT,
    created_at    TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_leagues_one_active
    ON leagues(game, region) WHERE is_active = 1;

CREATE TABLE IF NOT EXISTS snapshots (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    league_key      TEXT NOT NULL REFERENCES leagues(league_key),
    game            TEXT NOT NULL CHECK (game IN ('poe1', 'poe2')),
    snap_date       TEXT NOT NULL,
    generated_at    TEXT NOT NULL,
    source          TEXT NOT NULL DEFAULT 'poecurrency.top',
    divine_in_chaos REAL NOT NULL,
    base_unit       TEXT NOT NULL,
    base_in_chaos   REAL NOT NULL,
    item_count      INTEGER NOT NULL DEFAULT 0,
    volume_count    INTEGER NOT NULL DEFAULT 0,
    is_validated    INTEGER NOT NULL DEFAULT 0,
    source_file     TEXT,
    UNIQUE(league_key, snap_date)
);
CREATE INDEX IF NOT EXISTS idx_snapshots_league_date
    ON snapshots(league_key, snap_date DESC);

CREATE TABLE IF NOT EXISTS snapshot_items (
    snapshot_id         INTEGER NOT NULL REFERENCES snapshots(id) ON DELETE CASCADE,
    league_key          TEXT NOT NULL,
    snap_date           TEXT NOT NULL,
    item_key            TEXT NOT NULL,
    item_name           TEXT,
    engname             TEXT,
    category            TEXT,
    currency_unit       TEXT,
    buy_avg             REAL,
    sell_avg            REAL,
    buy_avg_12h         REAL,
    sell_avg_12h        REAL,
    buy_avg_24h         REAL,
    sell_avg_24h        REAL,
    buy_avg_yesterday   REAL,
    sell_avg_yesterday  REAL,
    buy_avg_ratio       REAL,
    sell_avg_ratio      REAL,
    latest_buy1         REAL,
    latest_sell1        REAL,
    latest_datetime     TEXT,
    price_in_chaos      REAL,
    sell_price_in_chaos REAL,
    sell_value          REAL,
    sell_units          REAL,
    buy_units           REAL,
    sell_value_in_chaos REAL,
    raw_json            TEXT,
    PRIMARY KEY (snapshot_id, item_key)
);
CREATE INDEX IF NOT EXISTS idx_items_league_item_date
    ON snapshot_items(league_key, item_key, snap_date);
CREATE INDEX IF NOT EXISTS idx_items_league_date
    ON snapshot_items(league_key, snap_date);

CREATE TABLE IF NOT EXISTS schema_migrations (
    version     INTEGER PRIMARY KEY,
    applied_at  TEXT NOT NULL,
    description TEXT
);
"""


class MarketDBError(RuntimeError):
    """市场数据库基础异常。"""


class StaleLeagueDataError(MarketDBError):
    """上游数据时间戳早于目标赛季开始时间（防跨赛季污染）。"""


class AnchorIntegrityError(MarketDBError):
    """锚点通货（Divine Orb / Chaos Orb）价格缺失或为 0。"""


def normalize_name(name: str) -> str:
    return " ".join(str(name or "").strip().lower().split())


def now_shanghai() -> datetime:
    return datetime.now(TZ_SHANGHAI)


def parse_shanghai_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ_SHANGHAI)
    return dt.astimezone(TZ_SHANGHAI)


def resolve_db_path(db_arg: str | Path | None = None) -> Path:
    if db_arg:
        return Path(db_arg).expanduser()
    env_val = os.environ.get("POEDB_MARKET_DB", "").strip()
    if env_val:
        return Path(env_val).expanduser()
    return DEFAULT_DB_PATH


def connect(db_path: str | Path | None = None) -> sqlite3.Connection:
    path = resolve_db_path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    now_iso = now_shanghai().isoformat(timespec="seconds")
    with conn:
        conn.executescript(SCHEMA_SQL)
        conn.execute(
            """
            INSERT OR IGNORE INTO schema_migrations (version, applied_at, description)
            VALUES (1, ?, 'Initial 4-table market snapshot schema with league isolation')
            """,
            (now_iso,),
        )
        for lg in SEED_LEAGUES:
            conn.execute(
                """
                INSERT OR IGNORE INTO leagues (
                    league_key, game, region, display_name, ninja_league,
                    source_tag, starts_at, ends_at, is_active, notes, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    lg["league_key"],
                    lg["game"],
                    lg["region"],
                    lg["display_name"],
                    lg["ninja_league"],
                    lg["source_tag"],
                    lg["starts_at"],
                    lg["ends_at"],
                    lg["is_active"],
                    lg["notes"],
                    now_iso,
                ),
            )


def resolve_league(
    conn: sqlite3.Connection,
    *,
    game: str = "poe2",
    league: str | None = None,
    now: datetime | None = None,
    region: str = "cn",
) -> dict[str, Any]:
    """按 --league > POEDB_LEAGUE > 当前北京时间唯一时间窗解析赛季。"""
    explicit = (league or os.environ.get("POEDB_LEAGUE") or "").strip()
    if explicit:
        row = conn.execute(
            "SELECT * FROM leagues WHERE league_key = ? AND game = ? AND region = ?",
            (explicit, game, region),
        ).fetchone()
        if row is None:
            raise MarketDBError(f"未在 leagues 表找到赛季: league_key={explicit!r}, game={game!r}")
        return dict(row)

    ref_now = now if now is not None else now_shanghai()
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=TZ_SHANGHAI)
    else:
        ref_now = ref_now.astimezone(TZ_SHANGHAI)

    rows = conn.execute(
        "SELECT * FROM leagues WHERE game = ? AND region = ? ORDER BY starts_at ASC",
        (game, region),
    ).fetchall()
    matched: list[dict[str, Any]] = []
    for row in rows:
        starts_at = parse_shanghai_dt(row["starts_at"])
        ends_at = parse_shanghai_dt(row["ends_at"])
        if starts_at is None:
            continue
        if starts_at <= ref_now and (ends_at is None or ref_now < ends_at):
            matched.append(dict(row))

    if len(matched) == 0:
        raise MarketDBError(
            f"当前时间 {ref_now.isoformat(timespec='seconds')} 未匹配到任何 {game}/{region} 赛季"
        )
    if len(matched) > 1:
        keys = ", ".join(m["league_key"] for m in matched)
        raise MarketDBError(
            f"当前时间 {ref_now.isoformat(timespec='seconds')} 匹配到多个重叠赛季: {keys}"
        )
    return matched[0]


def _first_nonzero(item: dict[str, Any], fields: tuple[str, ...]) -> float | None:
    for f in fields:
        v = item.get(f)
        if isinstance(v, (int, float)) and v > 0:
            return float(v)
    return None


def value_in_chaos(raw: float | int | None, unit: str | None, anchors: dict[str, Any]) -> float | None:
    if raw is None:
        return None
    if unit == "d":
        return float(raw) * float(anchors["divine_in_chaos"])
    if unit == anchors.get("base_unit"):
        return float(raw) * float(anchors["base_in_chaos"])
    return None


def item_price_in_chaos(
    game: str,
    item: dict[str, Any] | None,
    anchors: dict[str, Any],
    fields: tuple[str, ...] = PRICE_FIELDS,
) -> float | None:
    if not item:
        return None
    price = _first_nonzero(item, fields)
    unit = item.get("currency_unit")
    if price is not None:
        return value_in_chaos(price, unit, anchors)
    eng = item.get("engname")
    if game == "poe2" and eng == "Exalted Orb":
        return float(anchors["base_in_chaos"])
    if eng == "Chaos Orb":
        return 1.0
    return None


def max_item_latest_datetime(items: dict[str, dict[str, Any]]) -> datetime | None:
    best: datetime | None = None
    for it in items.values():
        dt = parse_shanghai_dt(it.get("latest_datetime"))
        if dt is not None and (best is None or dt > best):
            best = dt
    return best


def validate_anchors(items: dict[str, dict[str, Any]], anchors: dict[str, Any] | None) -> None:
    if not anchors:
        raise AnchorIntegrityError("anchors 缺失")
    div_c = anchors.get("divine_in_chaos")
    base_c = anchors.get("base_in_chaos")
    if not isinstance(div_c, (int, float)) or div_c <= 0:
        raise AnchorIntegrityError(f"divine_in_chaos 非法或为 0: {div_c!r}")
    if not isinstance(base_c, (int, float)) or base_c <= 0:
        raise AnchorIntegrityError(f"base_in_chaos 非法或为 0: {base_c!r}")

    div_item = items.get("divine orb")
    chaos_item = items.get("chaos orb")
    if not div_item or _first_nonzero(div_item, PRICE_FIELDS) is None:
        raise AnchorIntegrityError("Divine Orb 价格缺失或为 0")
    if not chaos_item or _first_nonzero(chaos_item, PRICE_FIELDS) is None:
        raise AnchorIntegrityError("Chaos Orb 价格缺失或为 0")


def _extract_raw_json(item: dict[str, Any]) -> str | None:
    extra = {k: v for k, v in item.items() if k not in KNOWN_ITEM_COLUMNS}
    if not extra:
        return None
    return json.dumps(extra, ensure_ascii=False)


def upsert_snapshot(
    conn: sqlite3.Connection,
    *,
    league_key: str,
    game: str,
    snap_date: str,
    generated_at: str,
    anchors: dict[str, Any],
    items: dict[str, dict[str, Any]],
    volumes: dict[str, dict[str, Any]] | None = None,
    is_validated: int = 0,
    source_file: str | None = None,
    allow_stale_league: bool = False,
) -> int:
    """校验护栏并在单事务内原子写入 snapshots + snapshot_items。"""
    league_row = conn.execute(
        "SELECT * FROM leagues WHERE league_key = ?", (league_key,)
    ).fetchone()
    if league_row is None:
        raise MarketDBError(f"未知赛季 league_key={league_key!r}")

    # 护栏 1：时间戳护栏（防旧赛季残留数据污染新赛季）
    starts_at = parse_shanghai_dt(league_row["starts_at"])
    max_dt = max_item_latest_datetime(items)
    if starts_at is not None and max_dt is not None and max_dt < starts_at and not allow_stale_league:
        raise StaleLeagueDataError(
            f"道具最新时间 {max_dt.isoformat(timespec='seconds')} 早于赛季 {league_key} "
            f"开始时间 {starts_at.isoformat(timespec='seconds')}，拒绝写入（如需强制放行请传 --allow-stale-league）"
        )

    # 护栏 2：锚点完整性校验
    validate_anchors(items, anchors)

    vols = volumes or {}
    div_c = float(anchors["divine_in_chaos"])
    base_unit = str(anchors.get("base_unit") or "e")
    base_c = float(anchors["base_in_chaos"])

    # 护栏 3：同赛季同日唯一约束 + 单事务原子写入
    with conn:
        conn.execute(
            """
            INSERT INTO snapshots (
                league_key, game, snap_date, generated_at, source,
                divine_in_chaos, base_unit, base_in_chaos,
                item_count, volume_count, is_validated, source_file
            ) VALUES (?, ?, ?, ?, 'poecurrency.top', ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(league_key, snap_date) DO UPDATE SET
                game = excluded.game,
                generated_at = excluded.generated_at,
                divine_in_chaos = excluded.divine_in_chaos,
                base_unit = excluded.base_unit,
                base_in_chaos = excluded.base_in_chaos,
                item_count = excluded.item_count,
                volume_count = excluded.volume_count,
                is_validated = excluded.is_validated,
                source_file = COALESCE(excluded.source_file, snapshots.source_file)
            """,
            (
                league_key,
                game,
                snap_date,
                generated_at,
                div_c,
                base_unit,
                base_c,
                len(items),
                len(vols),
                int(bool(is_validated)),
                source_file,
            ),
        )
        snap_id = conn.execute(
            "SELECT id FROM snapshots WHERE league_key = ? AND snap_date = ?",
            (league_key, snap_date),
        ).fetchone()["id"]

        conn.execute("DELETE FROM snapshot_items WHERE snapshot_id = ?", (snap_id,))

        rows_to_insert = []
        for item_key, it in items.items():
            vol_key = normalize_name(it.get("engname") or item_key)
            vol = vols.get(vol_key)
            sell_val = vol.get("sell_value") if isinstance(vol, dict) else None
            sell_units = vol.get("sell_units") if isinstance(vol, dict) else None
            buy_units = vol.get("buy_units") if isinstance(vol, dict) else None
            sell_val_c = (
                value_in_chaos(sell_val, it.get("currency_unit"), anchors)
                if sell_val is not None
                else None
            )
            rows_to_insert.append(
                (
                    snap_id,
                    league_key,
                    snap_date,
                    item_key,
                    it.get("item_name"),
                    it.get("engname"),
                    it.get("_cat"),
                    it.get("currency_unit"),
                    it.get("buy_avg"),
                    it.get("sell_avg"),
                    it.get("buy_avg_12h"),
                    it.get("sell_avg_12h"),
                    it.get("buy_avg_24h"),
                    it.get("sell_avg_24h"),
                    it.get("buy_avg_yesterday"),
                    it.get("sell_avg_yesterday"),
                    it.get("buy_avg_ratio"),
                    it.get("sell_avg_ratio"),
                    it.get("latest_buy1"),
                    it.get("latest_sell1"),
                    it.get("latest_datetime"),
                    item_price_in_chaos(game, it, anchors, ("buy_avg", "sell_avg", "latest_buy1", "latest_sell1")),
                    item_price_in_chaos(game, it, anchors, ("sell_avg", "buy_avg", "latest_sell1", "latest_buy1")),
                    sell_val,
                    sell_units,
                    buy_units,
                    sell_val_c,
                    _extract_raw_json(it),
                )
            )

        conn.executemany(
            """
            INSERT INTO snapshot_items (
                snapshot_id, league_key, snap_date, item_key,
                item_name, engname, category, currency_unit,
                buy_avg, sell_avg, buy_avg_12h, sell_avg_12h,
                buy_avg_24h, sell_avg_24h, buy_avg_yesterday, sell_avg_yesterday,
                buy_avg_ratio, sell_avg_ratio, latest_buy1, latest_sell1,
                latest_datetime, price_in_chaos, sell_price_in_chaos,
                sell_value, sell_units, buy_units, sell_value_in_chaos, raw_json
            ) VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
            )
            """,
            rows_to_insert,
        )
    return int(snap_id)


def update_snapshot_volumes(
    conn: sqlite3.Connection,
    *,
    league_key: str,
    snap_date: str,
    anchors: dict[str, Any],
    volumes: dict[str, dict[str, Any]],
) -> None:
    """刷新指定赛季某日快照的挂单量（仅限同 league_key + snap_date）。"""
    snap = conn.execute(
        "SELECT id FROM snapshots WHERE league_key = ? AND snap_date = ?",
        (league_key, snap_date),
    ).fetchone()
    if snap is None:
        return
    snap_id = snap["id"]
    rows = conn.execute(
        "SELECT item_key, engname, currency_unit FROM snapshot_items WHERE snapshot_id = ?",
        (snap_id,),
    ).fetchall()
    updates = []
    for r in rows:
        vol_key = normalize_name(r["engname"] or r["item_key"])
        vol = volumes.get(vol_key)
        sell_val = vol.get("sell_value") if isinstance(vol, dict) else None
        sell_units = vol.get("sell_units") if isinstance(vol, dict) else None
        buy_units = vol.get("buy_units") if isinstance(vol, dict) else None
        sell_val_c = (
            value_in_chaos(sell_val, r["currency_unit"], anchors)
            if sell_val is not None
            else None
        )
        updates.append((sell_val, sell_units, buy_units, sell_val_c, snap_id, r["item_key"]))

    with conn:
        conn.execute(
            "UPDATE snapshots SET volume_count = ? WHERE id = ?",
            (len(volumes), snap_id),
        )
        conn.executemany(
            """
            UPDATE snapshot_items
            SET sell_value = ?, sell_units = ?, buy_units = ?, sell_value_in_chaos = ?
            WHERE snapshot_id = ? AND item_key = ?
            """,
            updates,
        )


def _row_to_item_dict(row: sqlite3.Row) -> dict[str, Any]:
    it: dict[str, Any] = {
        "item_name": row["item_name"],
        "engname": row["engname"],
        "_cat": row["category"],
        "currency_unit": row["currency_unit"],
        "buy_avg": row["buy_avg"],
        "sell_avg": row["sell_avg"],
        "buy_avg_12h": row["buy_avg_12h"],
        "sell_avg_12h": row["sell_avg_12h"],
        "buy_avg_24h": row["buy_avg_24h"],
        "sell_avg_24h": row["sell_avg_24h"],
        "buy_avg_yesterday": row["buy_avg_yesterday"],
        "sell_avg_yesterday": row["sell_avg_yesterday"],
        "buy_avg_ratio": row["buy_avg_ratio"],
        "sell_avg_ratio": row["sell_avg_ratio"],
        "latest_buy1": row["latest_buy1"],
        "latest_sell1": row["latest_sell1"],
        "latest_datetime": row["latest_datetime"],
    }
    if row["raw_json"]:
        try:
            extra = json.loads(row["raw_json"])
            if isinstance(extra, dict):
                it.update(extra)
        except json.JSONDecodeError:
            pass
    return it


def _hydrate_snapshot(conn: sqlite3.Connection, snap_row: sqlite3.Row) -> dict[str, Any]:
    item_rows = conn.execute(
        "SELECT * FROM snapshot_items WHERE snapshot_id = ?",
        (snap_row["id"],),
    ).fetchall()
    items: dict[str, dict[str, Any]] = {}
    volumes: dict[str, dict[str, Any]] = {}
    for r in item_rows:
        key = r["item_key"]
        items[key] = _row_to_item_dict(r)
        if r["sell_value"] is not None or r["sell_units"] is not None or r["buy_units"] is not None:
            vkey = normalize_name(r["engname"] or key)
            volumes[vkey] = {
                "sell_value": r["sell_value"],
                "sell_units": r["sell_units"],
                "buy_units": r["buy_units"],
            }
    anchors = {
        "divine_in_chaos": snap_row["divine_in_chaos"],
        "base_unit": snap_row["base_unit"],
        "base_in_chaos": snap_row["base_in_chaos"],
    }
    return {
        "snapshot": dict(snap_row),
        "anchors": anchors,
        "items": items,
        "volumes": volumes,
    }


def get_snapshot(
    conn: sqlite3.Connection, *, league_key: str, snap_date: str
) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM snapshots WHERE league_key = ? AND snap_date = ?",
        (league_key, snap_date),
    ).fetchone()
    if row is None:
        return None
    return _hydrate_snapshot(conn, row)


def get_latest_snapshot_before(
    conn: sqlite3.Connection, *, league_key: str, before_date: str
) -> dict[str, Any] | None:
    """仅限同一 league_key 回退，严禁跨赛季查询。"""
    row = conn.execute(
        """
        SELECT * FROM snapshots
        WHERE league_key = ? AND snap_date < ?
        ORDER BY snap_date DESC
        LIMIT 1
        """,
        (league_key, before_date),
    ).fetchone()
    if row is None:
        return None
    return _hydrate_snapshot(conn, row)


def load_history_snapshots(
    conn: sqlite3.Connection, *, league_key: str, before_date: str, days: int
) -> dict[str, dict[str, Any]]:
    """按日期升序返回同一 league_key 下 before_date 之前最近 N 天快照。"""
    if days and days > 0:
        rows = conn.execute(
            """
            SELECT * FROM snapshots
            WHERE league_key = ? AND snap_date < ?
            ORDER BY snap_date DESC
            LIMIT ?
            """,
            (league_key, before_date, int(days)),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT * FROM snapshots
            WHERE league_key = ? AND snap_date < ?
            ORDER BY snap_date DESC
            """,
            (league_key, before_date),
        ).fetchall()

    out: dict[str, dict[str, Any]] = {}
    for row in reversed(rows):
        out[row["snap_date"]] = _hydrate_snapshot(conn, row)
    return out


def count_league_days(
    conn: sqlite3.Connection, *, league_key: str, up_to_date: str | None = None
) -> int:
    if up_to_date:
        row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM snapshots WHERE league_key = ? AND snap_date <= ?",
            (league_key, up_to_date),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM snapshots WHERE league_key = ?",
            (league_key,),
        ).fetchone()
    return int(row["cnt"])


def import_json_dir(
    conn: sqlite3.Connection,
    *,
    league_key: str,
    json_dir: str | Path,
    game: str = "poe2",
    allow_stale_league: bool = False,
) -> dict[str, int]:
    base = Path(json_dir).expanduser()
    if not base.is_dir():
        raise MarketDBError(f"导入目录不存在: {base}")

    files = sorted(base.glob("market-*.json"))
    if not files:
        raise MarketDBError(f"目录下未找到 market-*.json: {base}")

    imported = 0
    total_items = 0
    for f in files:
        snap_date = f.stem.replace("market-", "")
        data = json.loads(f.read_text(encoding="utf-8"))
        items = data.get("items") or {}
        volumes = data.get("volumes") or {}
        anchors = data.get("anchors") or {}
        generated_at = data.get("generated_at") or f"{snap_date}T00:00:00+08:00"
        file_game = data.get("game") or game
        upsert_snapshot(
            conn,
            league_key=league_key,
            game=file_game,
            snap_date=snap_date,
            generated_at=generated_at,
            anchors=anchors,
            items=items,
            volumes=volumes,
            is_validated=0,
            source_file=f.name,
            allow_stale_league=allow_stale_league,
        )
        imported += 1
        total_items += len(items)
    return {"files": imported, "items": total_items}


def backup_db(
    db_path: str | Path | None = None,
    out_dir: str | Path | None = None,
    keep: int = 7,
    today: str | None = None,
) -> Path:
    src_path = resolve_db_path(db_path)
    if not src_path.exists():
        raise MarketDBError(f"数据库文件不存在，无法备份: {src_path}")

    dest_dir = Path(out_dir).expanduser() if out_dir else DEFAULT_BACKUP_DIR
    dest_dir.mkdir(parents=True, exist_ok=True)
    day_str = today or now_shanghai().strftime("%Y-%m-%d")
    dest_path = dest_dir / f"market-{day_str}.sqlite3"
    tmp_path = dest_dir / f".market-{day_str}.sqlite3.tmp"

    src_conn = sqlite3.connect(str(src_path), timeout=5.0)
    dst_conn = sqlite3.connect(str(tmp_path))
    try:
        with dst_conn:
            src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()

    tmp_path.replace(dest_path)

    if keep > 0:
        backups = sorted(dest_dir.glob("market-*.sqlite3"))
        if len(backups) > keep:
            for old in backups[: len(backups) - keep]:
                old.unlink(missing_ok=True)
    return dest_path


def get_stats(conn: sqlite3.Connection, league_key: str | None = None) -> dict[str, Any]:
    if league_key:
        rows = conn.execute(
            """
            SELECT l.league_key, l.display_name, l.game, l.starts_at, l.ends_at,
                   COUNT(s.id) AS snapshot_count,
                   COALESCE(SUM(s.item_count), 0) AS item_count,
                   COALESCE(SUM(CASE WHEN s.volume_count > 0 THEN 1 ELSE 0 END), 0) AS with_volume_count,
                   MIN(s.snap_date) AS min_date,
                   MAX(s.snap_date) AS max_date
            FROM leagues l
            LEFT JOIN snapshots s ON s.league_key = l.league_key
            WHERE l.league_key = ?
            GROUP BY l.league_key
            """,
            (league_key,),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT l.league_key, l.display_name, l.game, l.starts_at, l.ends_at,
                   COUNT(s.id) AS snapshot_count,
                   COALESCE(SUM(s.item_count), 0) AS item_count,
                   COALESCE(SUM(CASE WHEN s.volume_count > 0 THEN 1 ELSE 0 END), 0) AS with_volume_count,
                   MIN(s.snap_date) AS min_date,
                   MAX(s.snap_date) AS max_date
            FROM leagues l
            LEFT JOIN snapshots s ON s.league_key = l.league_key
            GROUP BY l.league_key
            ORDER BY l.starts_at ASC
            """
        ).fetchall()
    return {"leagues": [dict(r) for r in rows]}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="poedb-bilingual 本地 SQLite 行情库管理")
    ap.add_argument("--db", default=None, help="SQLite 数据库路径（默认 ~/.openclaw/workspace/data/poedb-market/market.sqlite3）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="初始化表结构与预置赛季")

    p_imp = sub.add_parser("import-json", help="幂等导入历史 market-*.json")
    p_imp.add_argument("--league", required=True, help="目标赛季 league_key（如 0.55）")
    p_imp.add_argument("--dir", required=True, help="包含 market-*.json 的目录")
    p_imp.add_argument("--game", default="poe2", choices=["poe1", "poe2"])
    p_imp.add_argument("--allow-stale-league", action="store_true", help="跳过时间戳护栏")

    p_bak = sub.add_parser("backup", help="使用 sqlite3.backup() 生成一致性备份")
    p_bak.add_argument("--keep", type=int, default=7, help="滚动保留天数（默认 7）")
    p_bak.add_argument("--out-dir", default=None, help="备份输出目录")

    p_st = sub.add_parser("stats", help="查看各赛季快照统计")
    p_st.add_argument("--league", default=None, help="仅查看指定赛季")

    args = ap.parse_args(argv)
    db_path = resolve_db_path(args.db)

    if args.cmd == "backup":
        dest = backup_db(db_path, out_dir=args.out_dir, keep=args.keep)
        print(f"[backup] 已备份至 {dest}")
        return 0

    conn = connect(db_path)
    try:
        init_db(conn)
        if args.cmd == "init":
            print(f"[init] 数据库就绪: {db_path}")
            return 0
        if args.cmd == "import-json":
            res = import_json_dir(
                conn,
                league_key=args.league,
                json_dir=args.dir,
                game=args.game,
                allow_stale_league=args.allow_stale_league,
            )
            print(f"[import-json] 赛季={args.league} 文件={res['files']} 道具={res['items']} -> {db_path}")
            return 0
        if args.cmd == "stats":
            st = get_stats(conn, league_key=args.league)
            print(json.dumps(st, ensure_ascii=False, indent=2))
            return 0
    except MarketDBError as e:
        print(f"[ERROR] {e}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
