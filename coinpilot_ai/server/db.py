"""TimescaleDB / PostgreSQL 持久化存储层，替代 SQLite 用于生产后端部署。"""
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
from decimal import Decimal
import json
import logging
from typing import LiteralString, Protocol, TypedDict
import uuid

import psycopg
from psycopg.rows import tuple_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from coinpilot_ai.market.buffer import CandleRow
from .okx_public import DerivativeMetricRow, OrderbookSnapshotRow

logger = logging.getLogger(__name__)


def json_safe(value: object) -> object:
    """将含 Decimal 与 dataclass 的业务对象转换为可序列化 JSON 结构。"""
    if isinstance(value, Decimal):
        return str(value)
    if is_dataclass(value) and not isinstance(value, type):
        return json_safe(asdict(value))
    if isinstance(value, Mapping):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(item) for item in value]
    return value


class CoverageStat(TypedDict):
    instrument: str
    bar: str
    count: int
    begin: int | None
    end: int | None


class FundingCoverageStat(TypedDict):
    instrument: str
    count: int
    begin: int | None
    end: int | None


class DerivativeCoverageStat(TypedDict):
    instrument: str
    period: str
    count: int
    begin: int | None
    end: int | None


class OrderbookCoverageStat(TypedDict):
    instrument: str
    count: int
    begin: int | None
    end: int | None


class DatabaseHealth(TypedDict):
    ok: bool
    timescaledb_enabled: bool
    timescaledb_version: str | None


class StorageProtocol(Protocol):
    def initialize(self) -> None: ...
    def close(self) -> None: ...
    def health(self) -> DatabaseHealth: ...
    def ensure_default_symbols(self, symbols: Sequence[str]) -> list[str]: ...
    def list_watched_symbols(self) -> list[str]: ...
    def add_watched_symbol(self, instrument: str) -> list[str]: ...
    def remove_watched_symbol(self, instrument: str) -> list[str]: ...
    def upsert_instruments(self, specs: Sequence[Mapping[str, object]]) -> int: ...
    def get_instrument(self, inst_id: str) -> dict[str, object] | None: ...
    def list_instruments(self) -> list[dict[str, object]]: ...
    def upsert_candles(self, instrument: str, bar: str, rows: Iterable[CandleRow], source: str = "okx") -> int: ...
    def get_candles(self, instrument: str, bar: str, begin_ms: int, end_ms: int) -> list[CandleRow]: ...
    def latest_candle_stamp(self, instrument: str, bar: str) -> int | None: ...
    def candle_coverage(self) -> list[CoverageStat]: ...
    def upsert_funding_rates(self, instrument: str, rows: Iterable[tuple[int, Decimal]], source: str = "okx") -> int: ...
    def get_funding_rates(self, instrument: str, begin_ms: int, end_ms: int) -> list[tuple[int, Decimal]]: ...
    def latest_funding_stamp(self, instrument: str) -> int | None: ...
    def funding_coverage(self) -> list[FundingCoverageStat]: ...
    def upsert_spot_candles(self, instrument: str, bar: str, rows: Iterable[CandleRow], source: str = "okx") -> int: ...
    def get_spot_candles(self, instrument: str, bar: str, begin_ms: int, end_ms: int) -> list[CandleRow]: ...
    def latest_spot_candle_stamp(self, instrument: str, bar: str) -> int | None: ...
    def spot_candle_coverage(self) -> list[CoverageStat]: ...
    def upsert_derivative_metrics(self, instrument: str, rows: Iterable[DerivativeMetricRow]) -> int: ...
    def get_derivative_metrics(self, instrument: str, period: str, begin_ms: int, end_ms: int) -> list[DerivativeMetricRow]: ...
    def derivative_coverage(self) -> list[DerivativeCoverageStat]: ...
    def upsert_orderbook_snapshots(self, instrument: str, rows: Iterable[OrderbookSnapshotRow]) -> int: ...
    def get_orderbook_snapshots(self, instrument: str, begin_ms: int, end_ms: int) -> list[OrderbookSnapshotRow]: ...
    def orderbook_coverage(self) -> list[OrderbookCoverageStat]: ...
    def put_record(self, kind: str, key: str, value: Mapping[str, object], scope: str = "global") -> dict[str, object]: ...
    def append_record(self, kind: str, value: Mapping[str, object], scope: str = "global") -> str: ...
    def get_record(self, kind: str, key: str, scope: str = "global") -> dict[str, object] | None: ...
    def list_records(self, kind: str, scope: str = "global", limit: int = 100) -> list[tuple[str, dict[str, object]]]: ...
    def delete_record(self, kind: str, key: str, scope: str = "global") -> bool: ...


class TimescaleStore:
    """基于 PostgreSQL 16 + TimescaleDB 的高性能时序与业务存储。"""

    def __init__(self, dsn: str, *, min_size: int = 2, max_size: int = 12) -> None:
        self.dsn = dsn
        self.pool: ConnectionPool[psycopg.Connection[tuple[object, ...]]] = ConnectionPool(
            conninfo=dsn,
            min_size=min_size,
            max_size=max_size,
            kwargs={"row_factory": tuple_row},
            open=True,
        )
        self.timescaledb_enabled = False
        self.timescaledb_version: str | None = None

    def close(self) -> None:
        self.pool.close()

    def initialize(self) -> None:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS instruments (
                        inst_id TEXT PRIMARY KEY,
                        spec JSONB NOT NULL,
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    );

                    CREATE TABLE IF NOT EXISTS watched_symbols (
                        instrument TEXT PRIMARY KEY,
                        enabled BOOLEAN NOT NULL DEFAULT TRUE,
                        added_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    );

                    CREATE TABLE IF NOT EXISTS candles (
                        instrument TEXT NOT NULL,
                        bar TEXT NOT NULL,
                        ts TIMESTAMPTZ NOT NULL,
                        stamp BIGINT NOT NULL,
                        open DOUBLE PRECISION NOT NULL,
                        high DOUBLE PRECISION NOT NULL,
                        low DOUBLE PRECISION NOT NULL,
                        close DOUBLE PRECISION NOT NULL,
                        volume DOUBLE PRECISION NOT NULL,
                        volume_ccy DOUBLE PRECISION NOT NULL,
                        volume_quote DOUBLE PRECISION NOT NULL,
                        confirmed SMALLINT NOT NULL,
                        source TEXT NOT NULL DEFAULT 'okx',
                        PRIMARY KEY (instrument, bar, ts)
                    );
                    CREATE INDEX IF NOT EXISTS idx_candles_inst_bar_stamp
                        ON candles (instrument, bar, stamp DESC);

                    CREATE TABLE IF NOT EXISTS funding_rates (
                        instrument TEXT NOT NULL,
                        ts TIMESTAMPTZ NOT NULL,
                        stamp BIGINT NOT NULL,
                        rate NUMERIC(24, 12) NOT NULL,
                        source TEXT NOT NULL DEFAULT 'okx',
                        PRIMARY KEY (instrument, ts)
                    );
                    CREATE INDEX IF NOT EXISTS idx_funding_inst_stamp
                        ON funding_rates (instrument, stamp DESC);

                    CREATE TABLE IF NOT EXISTS spot_candles (
                        instrument TEXT NOT NULL,
                        bar TEXT NOT NULL,
                        ts TIMESTAMPTZ NOT NULL,
                        stamp BIGINT NOT NULL,
                        open DOUBLE PRECISION NOT NULL,
                        high DOUBLE PRECISION NOT NULL,
                        low DOUBLE PRECISION NOT NULL,
                        close DOUBLE PRECISION NOT NULL,
                        volume DOUBLE PRECISION NOT NULL,
                        volume_ccy DOUBLE PRECISION NOT NULL,
                        volume_quote DOUBLE PRECISION NOT NULL,
                        confirmed SMALLINT NOT NULL,
                        source TEXT NOT NULL DEFAULT 'okx',
                        PRIMARY KEY (instrument, bar, ts)
                    );
                    CREATE INDEX IF NOT EXISTS idx_spot_candles_inst_bar_stamp
                        ON spot_candles (instrument, bar, stamp DESC);

                    CREATE TABLE IF NOT EXISTS derivative_metrics (
                        instrument TEXT NOT NULL,
                        period TEXT NOT NULL,
                        ts TIMESTAMPTZ NOT NULL,
                        stamp BIGINT NOT NULL,
                        oi_usd DOUBLE PRECISION,
                        oi_vol_usd DOUBLE PRECISION,
                        long_short_ratio DOUBLE PRECISION,
                        taker_buy_usd DOUBLE PRECISION,
                        taker_sell_usd DOUBLE PRECISION,
                        basis_pct DOUBLE PRECISION,
                        spot_close DOUBLE PRECISION,
                        swap_close DOUBLE PRECISION,
                        PRIMARY KEY (instrument, period, ts)
                    );
                    CREATE INDEX IF NOT EXISTS idx_deriv_inst_period_stamp
                        ON derivative_metrics (instrument, period, stamp DESC);

                    CREATE TABLE IF NOT EXISTS orderbook_snapshots (
                        instrument TEXT NOT NULL,
                        ts TIMESTAMPTZ NOT NULL,
                        stamp BIGINT NOT NULL,
                        best_bid DOUBLE PRECISION NOT NULL,
                        best_ask DOUBLE PRECISION NOT NULL,
                        mid_price DOUBLE PRECISION NOT NULL,
                        spread_bps DOUBLE PRECISION NOT NULL,
                        bid_depth_20 DOUBLE PRECISION NOT NULL,
                        ask_depth_20 DOUBLE PRECISION NOT NULL,
                        bid_depth_05pct DOUBLE PRECISION NOT NULL,
                        ask_depth_05pct DOUBLE PRECISION NOT NULL,
                        imbalance_20 DOUBLE PRECISION NOT NULL,
                        imbalance_05pct DOUBLE PRECISION NOT NULL,
                        PRIMARY KEY (instrument, ts)
                    );
                    CREATE INDEX IF NOT EXISTS idx_ob_inst_stamp
                        ON orderbook_snapshots (instrument, stamp DESC);

                    CREATE TABLE IF NOT EXISTS records (
                        scope TEXT NOT NULL,
                        kind TEXT NOT NULL,
                        id TEXT NOT NULL,
                        body JSONB NOT NULL,
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        PRIMARY KEY (scope, kind, id)
                    );
                    CREATE INDEX IF NOT EXISTS idx_records_scope_kind_time
                        ON records (scope, kind, updated_at DESC, id);
                    CREATE INDEX IF NOT EXISTS idx_records_body_gin
                        ON records USING GIN (body);
                    """
                )
            conn.commit()

        # 启用 TimescaleDB 超表与自动列式压缩（若当前实例未装扩展则安全降级为标准 PG 表）。
        with self.pool.connection() as conn:
            try:
                with conn.cursor() as cur:
                    cur.execute("CREATE EXTENSION IF NOT EXISTS timescaledb")
                    cur.execute("SELECT extversion FROM pg_extension WHERE extname = 'timescaledb'")
                    ver_row = cur.fetchone()
                    self.timescaledb_version = str(ver_row[0]) if ver_row and ver_row[0] is not None else None
                    self.timescaledb_enabled = self.timescaledb_version is not None
                    if self.timescaledb_enabled:
                        cur.execute(
                            "SELECT create_hypertable('candles', 'ts', chunk_time_interval => INTERVAL '30 days', if_not_exists => TRUE)"
                        )
                        cur.execute(
                            "SELECT create_hypertable('funding_rates', 'ts', chunk_time_interval => INTERVAL '90 days', if_not_exists => TRUE)"
                        )
                        cur.execute(
                            "SELECT create_hypertable('spot_candles', 'ts', chunk_time_interval => INTERVAL '30 days', if_not_exists => TRUE)"
                        )
                        cur.execute(
                            "SELECT create_hypertable('derivative_metrics', 'ts', chunk_time_interval => INTERVAL '30 days', if_not_exists => TRUE)"
                        )
                        cur.execute(
                            "SELECT create_hypertable('orderbook_snapshots', 'ts', chunk_time_interval => INTERVAL '7 days', if_not_exists => TRUE)"
                        )
                conn.commit()
            except psycopg.Error as exc:
                conn.rollback()
                logger.warning("TimescaleDB 扩展不可用，降级为标准 PostgreSQL 表：%s", exc)
                self.timescaledb_enabled = False
                self.timescaledb_version = None

        if self.timescaledb_enabled:
            compression_steps: tuple[tuple[str, LiteralString, LiteralString], ...] = (
                (
                    "candles",
                    """ALTER TABLE candles SET (
                        timescaledb.compress,
                        timescaledb.compress_segmentby = 'instrument,bar',
                        timescaledb.compress_orderby = 'ts DESC'
                    )""",
                    "SELECT add_compression_policy('candles', INTERVAL '14 days', if_not_exists => TRUE)",
                ),
                (
                    "spot_candles",
                    """ALTER TABLE spot_candles SET (
                        timescaledb.compress,
                        timescaledb.compress_segmentby = 'instrument,bar',
                        timescaledb.compress_orderby = 'ts DESC'
                    )""",
                    "SELECT add_compression_policy('spot_candles', INTERVAL '14 days', if_not_exists => TRUE)",
                ),
                (
                    "derivative_metrics",
                    """ALTER TABLE derivative_metrics SET (
                        timescaledb.compress,
                        timescaledb.compress_segmentby = 'instrument,period',
                        timescaledb.compress_orderby = 'ts DESC'
                    )""",
                    "SELECT add_compression_policy('derivative_metrics', INTERVAL '14 days', if_not_exists => TRUE)",
                ),
                (
                    "orderbook_snapshots",
                    """ALTER TABLE orderbook_snapshots SET (
                        timescaledb.compress,
                        timescaledb.compress_segmentby = 'instrument',
                        timescaledb.compress_orderby = 'ts DESC'
                    )""",
                    "SELECT add_compression_policy('orderbook_snapshots', INTERVAL '7 days', if_not_exists => TRUE)",
                ),
            )
            for table_name, alter_sql, policy_sql in compression_steps:
                with self.pool.connection() as conn:
                    try:
                        with conn.cursor() as cur:
                            cur.execute(alter_sql)
                            cur.execute(policy_sql)
                        conn.commit()
                    except psycopg.Error as exc:
                        conn.rollback()
                        logger.info("跳过 %s 压缩策略配置：%s", table_name, exc)

    def health(self) -> DatabaseHealth:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
        return {
            "ok": True,
            "timescaledb_enabled": self.timescaledb_enabled,
            "timescaledb_version": self.timescaledb_version,
        }

    def ensure_default_symbols(self, symbols: Sequence[str]) -> list[str]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM watched_symbols")
                count_row = cur.fetchone()
                count = int(count_row[0]) if count_row and isinstance(count_row[0], int) else 0
                if count == 0 and symbols:
                    cur.executemany(
                        "INSERT INTO watched_symbols (instrument, enabled) VALUES (%s, TRUE) ON CONFLICT (instrument) DO NOTHING",
                        [(sym,) for sym in symbols],
                    )
            conn.commit()
        return self.list_watched_symbols()

    def list_watched_symbols(self) -> list[str]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT instrument FROM watched_symbols WHERE enabled = TRUE ORDER BY added_at ASC, instrument ASC")
                return [str(row[0]) for row in cur.fetchall()]

    def add_watched_symbol(self, instrument: str) -> list[str]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO watched_symbols (instrument, enabled) VALUES (%s, TRUE)
                    ON CONFLICT (instrument) DO UPDATE SET enabled = TRUE
                    """,
                    (instrument,),
                )
            conn.commit()
        return self.list_watched_symbols()

    def remove_watched_symbol(self, instrument: str) -> list[str]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM watched_symbols WHERE instrument = %s", (instrument,))
            conn.commit()
        return self.list_watched_symbols()

    def upsert_instruments(self, specs: Sequence[Mapping[str, object]]) -> int:
        rows: list[tuple[str, Jsonb]] = []
        for spec in specs:
            inst_id = spec.get("instId")
            if isinstance(inst_id, str) and inst_id:
                rows.append((inst_id, Jsonb(json_safe(spec))))
        if not rows:
            return 0
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO instruments (inst_id, spec, updated_at) VALUES (%s, %s, NOW())
                    ON CONFLICT (inst_id) DO UPDATE SET spec = EXCLUDED.spec, updated_at = NOW()
                    """,
                    rows,
                )
            conn.commit()
        return len(rows)

    def get_instrument(self, inst_id: str) -> dict[str, object] | None:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT spec FROM instruments WHERE inst_id = %s", (inst_id,))
                row = cur.fetchone()
                if row and isinstance(row[0], dict):
                    return dict(row[0])
                return None

    def list_instruments(self) -> list[dict[str, object]]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT spec FROM instruments ORDER BY inst_id ASC")
                return [dict(row[0]) for row in cur.fetchall() if isinstance(row[0], dict)]

    def upsert_candles(self, instrument: str, bar: str, rows: Iterable[CandleRow], source: str = "okx") -> int:
        payload: list[tuple[object, ...]] = []
        for row in rows:
            stamp = int(row[0])
            ts = datetime.fromtimestamp(stamp / 1000, tz=timezone.utc)
            payload.append((
                instrument,
                bar,
                ts,
                stamp,
                float(row[1]),
                float(row[2]),
                float(row[3]),
                float(row[4]),
                float(row[5]),
                float(row[6]),
                float(row[7]),
                int(row[8]),
                source,
            ))
        if not payload:
            return 0
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO candles (
                        instrument, bar, ts, stamp, open, high, low, close,
                        volume, volume_ccy, volume_quote, confirmed, source
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (instrument, bar, ts) DO UPDATE SET
                        open = EXCLUDED.open,
                        high = EXCLUDED.high,
                        low = EXCLUDED.low,
                        close = EXCLUDED.close,
                        volume = EXCLUDED.volume,
                        volume_ccy = EXCLUDED.volume_ccy,
                        volume_quote = EXCLUDED.volume_quote,
                        confirmed = EXCLUDED.confirmed,
                        source = EXCLUDED.source
                    WHERE EXCLUDED.confirmed >= candles.confirmed
                    """,
                    payload,
                )
            conn.commit()
        return len(payload)

    def get_candles(self, instrument: str, bar: str, begin_ms: int, end_ms: int) -> list[CandleRow]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT stamp, open, high, low, close, volume, volume_ccy, volume_quote, confirmed
                    FROM candles
                    WHERE instrument = %s AND bar = %s AND stamp BETWEEN %s AND %s AND confirmed = 1
                    ORDER BY stamp ASC
                    """,
                    (instrument, bar, int(begin_ms), int(end_ms)),
                )
                return [
                    (
                        int(str(r[0])),
                        float(str(r[1])),
                        float(str(r[2])),
                        float(str(r[3])),
                        float(str(r[4])),
                        float(str(r[5])),
                        float(str(r[6])),
                        float(str(r[7])),
                        int(str(r[8])),
                    )
                    for r in cur.fetchall()
                ]

    def latest_candle_stamp(self, instrument: str, bar: str) -> int | None:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT MAX(stamp) FROM candles WHERE instrument = %s AND bar = %s AND confirmed = 1",
                    (instrument, bar),
                )
                row = cur.fetchone()
                return int(str(row[0])) if row and row[0] is not None else None

    def candle_coverage(self) -> list[CoverageStat]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT instrument, bar, COUNT(*), MIN(stamp), MAX(stamp)
                    FROM candles
                    WHERE confirmed = 1
                    GROUP BY instrument, bar
                    ORDER BY instrument ASC, bar ASC
                    """
                )
                return [
                    {
                        "instrument": str(r[0]),
                        "bar": str(r[1]),
                        "count": int(str(r[2])),
                        "begin": int(str(r[3])) if r[3] is not None else None,
                        "end": int(str(r[4])) if r[4] is not None else None,
                    }
                    for r in cur.fetchall()
                ]

    def upsert_funding_rates(self, instrument: str, rows: Iterable[tuple[int, Decimal]], source: str = "okx") -> int:
        payload: list[tuple[object, ...]] = []
        for stamp, rate in rows:
            ts = datetime.fromtimestamp(int(stamp) / 1000, tz=timezone.utc)
            payload.append((instrument, ts, int(stamp), rate, source))
        if not payload:
            return 0
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO funding_rates (instrument, ts, stamp, rate, source)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (instrument, ts) DO UPDATE SET
                        rate = EXCLUDED.rate,
                        source = EXCLUDED.source
                    """,
                    payload,
                )
            conn.commit()
        return len(payload)

    def get_funding_rates(self, instrument: str, begin_ms: int, end_ms: int) -> list[tuple[int, Decimal]]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT stamp, rate
                    FROM funding_rates
                    WHERE instrument = %s AND stamp BETWEEN %s AND %s
                    ORDER BY stamp ASC
                    """,
                    (instrument, int(begin_ms), int(end_ms)),
                )
                return [(int(str(r[0])), Decimal(str(r[1]))) for r in cur.fetchall()]

    def latest_funding_stamp(self, instrument: str) -> int | None:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT MAX(stamp) FROM funding_rates WHERE instrument = %s", (instrument,))
                row = cur.fetchone()
                return int(str(row[0])) if row and row[0] is not None else None

    def funding_coverage(self) -> list[FundingCoverageStat]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT instrument, COUNT(*), MIN(stamp), MAX(stamp)
                    FROM funding_rates
                    GROUP BY instrument
                    ORDER BY instrument ASC
                    """
                )
                return [
                    {
                        "instrument": str(r[0]),
                        "count": int(str(r[1])),
                        "begin": int(str(r[2])) if r[2] is not None else None,
                        "end": int(str(r[3])) if r[3] is not None else None,
                    }
                    for r in cur.fetchall()
                ]

    def upsert_spot_candles(self, instrument: str, bar: str, rows: Iterable[CandleRow], source: str = "okx") -> int:
        payload: list[tuple[object, ...]] = []
        for row in rows:
            stamp = int(row[0])
            ts = datetime.fromtimestamp(stamp / 1000, tz=timezone.utc)
            payload.append((
                instrument,
                bar,
                ts,
                stamp,
                float(row[1]),
                float(row[2]),
                float(row[3]),
                float(row[4]),
                float(row[5]),
                float(row[6]),
                float(row[7]),
                int(row[8]),
                source,
            ))
        if not payload:
            return 0
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO spot_candles (
                        instrument, bar, ts, stamp, open, high, low, close,
                        volume, volume_ccy, volume_quote, confirmed, source
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (instrument, bar, ts) DO UPDATE SET
                        open = EXCLUDED.open,
                        high = EXCLUDED.high,
                        low = EXCLUDED.low,
                        close = EXCLUDED.close,
                        volume = EXCLUDED.volume,
                        volume_ccy = EXCLUDED.volume_ccy,
                        volume_quote = EXCLUDED.volume_quote,
                        confirmed = EXCLUDED.confirmed,
                        source = EXCLUDED.source
                    WHERE EXCLUDED.confirmed >= spot_candles.confirmed
                    """,
                    payload,
                )
            conn.commit()
        return len(payload)

    def get_spot_candles(self, instrument: str, bar: str, begin_ms: int, end_ms: int) -> list[CandleRow]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT stamp, open, high, low, close, volume, volume_ccy, volume_quote, confirmed
                    FROM spot_candles
                    WHERE instrument = %s AND bar = %s AND stamp BETWEEN %s AND %s AND confirmed = 1
                    ORDER BY stamp ASC
                    """,
                    (instrument, bar, int(begin_ms), int(end_ms)),
                )
                return [
                    (
                        int(str(r[0])),
                        float(str(r[1])),
                        float(str(r[2])),
                        float(str(r[3])),
                        float(str(r[4])),
                        float(str(r[5])),
                        float(str(r[6])),
                        float(str(r[7])),
                        int(str(r[8])),
                    )
                    for r in cur.fetchall()
                ]

    def latest_spot_candle_stamp(self, instrument: str, bar: str) -> int | None:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT MAX(stamp) FROM spot_candles WHERE instrument = %s AND bar = %s AND confirmed = 1",
                    (instrument, bar),
                )
                row = cur.fetchone()
                return int(str(row[0])) if row and row[0] is not None else None

    def spot_candle_coverage(self) -> list[CoverageStat]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT instrument, bar, COUNT(*), MIN(stamp), MAX(stamp)
                    FROM spot_candles
                    WHERE confirmed = 1
                    GROUP BY instrument, bar
                    ORDER BY instrument ASC, bar ASC
                    """
                )
                return [
                    {
                        "instrument": str(r[0]),
                        "bar": str(r[1]),
                        "count": int(str(r[2])),
                        "begin": int(str(r[3])) if r[3] is not None else None,
                        "end": int(str(r[4])) if r[4] is not None else None,
                    }
                    for r in cur.fetchall()
                ]

    def upsert_derivative_metrics(self, instrument: str, rows: Iterable[DerivativeMetricRow]) -> int:
        payload: list[tuple[object, ...]] = []
        for row in rows:
            stamp = int(row["stamp"])
            ts = datetime.fromtimestamp(stamp / 1000, tz=timezone.utc)
            payload.append((
                instrument,
                row["period"],
                ts,
                stamp,
                row["oi_usd"],
                row["oi_vol_usd"],
                row["long_short_ratio"],
                row["taker_buy_usd"],
                row["taker_sell_usd"],
                row["basis_pct"],
                row["spot_close"],
                row["swap_close"],
            ))
        if not payload:
            return 0
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO derivative_metrics (
                        instrument, period, ts, stamp, oi_usd, oi_vol_usd, long_short_ratio,
                        taker_buy_usd, taker_sell_usd, basis_pct, spot_close, swap_close
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (instrument, period, ts) DO UPDATE SET
                        oi_usd = COALESCE(EXCLUDED.oi_usd, derivative_metrics.oi_usd),
                        oi_vol_usd = COALESCE(EXCLUDED.oi_vol_usd, derivative_metrics.oi_vol_usd),
                        long_short_ratio = COALESCE(EXCLUDED.long_short_ratio, derivative_metrics.long_short_ratio),
                        taker_buy_usd = COALESCE(EXCLUDED.taker_buy_usd, derivative_metrics.taker_buy_usd),
                        taker_sell_usd = COALESCE(EXCLUDED.taker_sell_usd, derivative_metrics.taker_sell_usd),
                        basis_pct = COALESCE(EXCLUDED.basis_pct, derivative_metrics.basis_pct),
                        spot_close = COALESCE(EXCLUDED.spot_close, derivative_metrics.spot_close),
                        swap_close = COALESCE(EXCLUDED.swap_close, derivative_metrics.swap_close)
                    """,
                    payload,
                )
            conn.commit()
        return len(payload)

    def get_derivative_metrics(self, instrument: str, period: str, begin_ms: int, end_ms: int) -> list[DerivativeMetricRow]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT stamp, period, oi_usd, oi_vol_usd, long_short_ratio,
                           taker_buy_usd, taker_sell_usd, basis_pct, spot_close, swap_close
                    FROM derivative_metrics
                    WHERE instrument = %s AND period = %s AND stamp BETWEEN %s AND %s
                    ORDER BY stamp ASC
                    """,
                    (instrument, period, int(begin_ms), int(end_ms)),
                )
                out: list[DerivativeMetricRow] = []
                for r in cur.fetchall():
                    out.append({
                        "stamp": int(str(r[0])),
                        "period": str(r[1]),
                        "oi_usd": float(str(r[2])) if r[2] is not None else None,
                        "oi_vol_usd": float(str(r[3])) if r[3] is not None else None,
                        "long_short_ratio": float(str(r[4])) if r[4] is not None else None,
                        "taker_buy_usd": float(str(r[5])) if r[5] is not None else None,
                        "taker_sell_usd": float(str(r[6])) if r[6] is not None else None,
                        "basis_pct": float(str(r[7])) if r[7] is not None else None,
                        "spot_close": float(str(r[8])) if r[8] is not None else None,
                        "swap_close": float(str(r[9])) if r[9] is not None else None,
                    })
                return out

    def derivative_coverage(self) -> list[DerivativeCoverageStat]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT instrument, period, COUNT(*), MIN(stamp), MAX(stamp)
                    FROM derivative_metrics
                    GROUP BY instrument, period
                    ORDER BY instrument ASC, period ASC
                    """
                )
                return [
                    {
                        "instrument": str(r[0]),
                        "period": str(r[1]),
                        "count": int(str(r[2])),
                        "begin": int(str(r[3])) if r[3] is not None else None,
                        "end": int(str(r[4])) if r[4] is not None else None,
                    }
                    for r in cur.fetchall()
                ]

    def upsert_orderbook_snapshots(self, instrument: str, rows: Iterable[OrderbookSnapshotRow]) -> int:
        payload: list[tuple[object, ...]] = []
        for row in rows:
            stamp = int(row["stamp"])
            ts = datetime.fromtimestamp(stamp / 1000, tz=timezone.utc)
            payload.append((
                instrument,
                ts,
                stamp,
                row["best_bid"],
                row["best_ask"],
                row["mid_price"],
                row["spread_bps"],
                row["bid_depth_20"],
                row["ask_depth_20"],
                row["bid_depth_05pct"],
                row["ask_depth_05pct"],
                row["imbalance_20"],
                row["imbalance_05pct"],
            ))
        if not payload:
            return 0
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO orderbook_snapshots (
                        instrument, ts, stamp, best_bid, best_ask, mid_price, spread_bps,
                        bid_depth_20, ask_depth_20, bid_depth_05pct, ask_depth_05pct,
                        imbalance_20, imbalance_05pct
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (instrument, ts) DO NOTHING
                    """,
                    payload,
                )
            conn.commit()
        return len(payload)

    def get_orderbook_snapshots(self, instrument: str, begin_ms: int, end_ms: int) -> list[OrderbookSnapshotRow]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT stamp, best_bid, best_ask, mid_price, spread_bps,
                           bid_depth_20, ask_depth_20, bid_depth_05pct, ask_depth_05pct,
                           imbalance_20, imbalance_05pct
                    FROM orderbook_snapshots
                    WHERE instrument = %s AND stamp BETWEEN %s AND %s
                    ORDER BY stamp ASC
                    """,
                    (instrument, int(begin_ms), int(end_ms)),
                )
                return [
                    {
                        "stamp": int(str(r[0])),
                        "best_bid": float(str(r[1])),
                        "best_ask": float(str(r[2])),
                        "mid_price": float(str(r[3])),
                        "spread_bps": float(str(r[4])),
                        "bid_depth_20": float(str(r[5])),
                        "ask_depth_20": float(str(r[6])),
                        "bid_depth_05pct": float(str(r[7])),
                        "ask_depth_05pct": float(str(r[8])),
                        "imbalance_20": float(str(r[9])),
                        "imbalance_05pct": float(str(r[10])),
                    }
                    for r in cur.fetchall()
                ]

    def orderbook_coverage(self) -> list[OrderbookCoverageStat]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT instrument, COUNT(*), MIN(stamp), MAX(stamp)
                    FROM orderbook_snapshots
                    GROUP BY instrument
                    ORDER BY instrument ASC
                    """
                )
                return [
                    {
                        "instrument": str(r[0]),
                        "count": int(str(r[1])),
                        "begin": int(str(r[2])) if r[2] is not None else None,
                        "end": int(str(r[3])) if r[3] is not None else None,
                    }
                    for r in cur.fetchall()
                ]

    def put_record(self, kind: str, key: str, value: Mapping[str, object], scope: str = "global") -> dict[str, object]:
        normalized = json.loads(json.dumps(json_safe(value), ensure_ascii=False))
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO records (scope, kind, id, body, updated_at)
                    VALUES (%s, %s, %s, %s, NOW())
                    ON CONFLICT (scope, kind, id) DO UPDATE SET
                        body = EXCLUDED.body,
                        updated_at = NOW()
                    """,
                    (scope, kind, key, Jsonb(normalized)),
                )
            conn.commit()
        return dict(normalized) if isinstance(normalized, dict) else {}

    def append_record(self, kind: str, value: Mapping[str, object], scope: str = "global") -> str:
        key = uuid.uuid4().hex
        self.put_record(kind, key, value, scope=scope)
        return key

    def get_record(self, kind: str, key: str, scope: str = "global") -> dict[str, object] | None:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT body FROM records WHERE scope = %s AND kind = %s AND id = %s",
                    (scope, kind, key),
                )
                row = cur.fetchone()
                if row and isinstance(row[0], dict):
                    return dict(row[0])
                return None

    def list_records(self, kind: str, scope: str = "global", limit: int = 100) -> list[tuple[str, dict[str, object]]]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT id, body FROM records
                    WHERE scope = %s AND kind = %s
                    ORDER BY updated_at DESC, id ASC
                    LIMIT %s
                    """,
                    (scope, kind, max(1, min(limit, 500))),
                )
                return [(str(r[0]), dict(r[1])) for r in cur.fetchall() if isinstance(r[1], dict)]

    def delete_record(self, kind: str, key: str, scope: str = "global") -> bool:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM records WHERE scope = %s AND kind = %s AND id = %s",
                    (scope, kind, key),
                )
                deleted = cur.rowcount > 0
            conn.commit()
        return deleted
