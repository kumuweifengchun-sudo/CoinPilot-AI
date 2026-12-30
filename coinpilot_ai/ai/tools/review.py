"""历史读取与交易归集在共享 I/O 队列执行，使用独立只读连接。"""
import json
from pathlib import Path
import sqlite3
import time
from typing import TYPE_CHECKING
from urllib.parse import quote
import uuid

from coinpilot_ai.core.store import encode
from coinpilot_ai.review.journal import aggregate, summarize
from coinpilot_ai.review.query import JournalQuery, JournalQueryError, MAX_HISTORY_DAYS, MAX_QUERY_ROWS
from coinpilot_ai.trading.models import instrument_id
from ..models import JsonValue, validate_integer, validate_payload, validate_text
from ..transport import RequestHandle
from .base import ToolCallback, ToolContext, ToolDefinition, ToolHandler, ToolResult
from .market import INSTRUMENT, payload, schema

if TYPE_CHECKING:
    from coinpilot_ai.application.service import CockpitService


class ReviewTools:
    def __init__(self, service: "CockpitService") -> None:
        self.service = service

    def definitions(self) -> list[ToolDefinition]:
        properties: dict[str, JsonValue] = {
            "instrument": INSTRUMENT,
            "begin": {"type": "integer", "minimum": 0},
            "end": {"type": "integer", "minimum": 1},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50},
            "trade_id": {"type": "string", "maxLength": 200},
        }
        return [
            ToolDefinition(name, description, schema(properties), "history", self._handler(name))
            for name, description in (
                ("get_trade_history", "读取当前作用域归集交易，保留费用和历史缺口标记"),
                ("get_trade_review", "按交易或时间范围读取程序计算的交易统计、理由及未归属费用"),
            )
        ]

    def _handler(self, name: str) -> ToolHandler:
        def handle(context: ToolContext, arguments: dict[str, JsonValue], callback: ToolCallback) -> RequestHandle:
            now = context.captured_at
            begin = validate_integer(arguments.get("begin", max(0, int(now) - 30 * 86400)), "开始时间")
            end = now if "end" not in arguments else validate_integer(arguments["end"], "结束时间", minimum=1)
            instrument = (
                instrument_id(validate_text(arguments["instrument"], "合约", nonempty=True))
                if "instrument" in arguments
                else None
            )
            limit = validate_integer(arguments.get("limit", 20), "记录数量", minimum=1)
            if begin > end or end > now or limit > 50:
                raise ValueError("历史时间范围或数量无效")
            scope, path = context.scope, self.service.store.path

            def operation() -> dict[str, JsonValue]:
                uri = "file:" + quote(Path(path).resolve().as_posix(), safe="/:") + "?mode=ro"
                with sqlite3.connect(uri, uri=True) as db:
                    query = JournalQuery(db)
                    query_begin, query_end, query_instrument = float(begin), float(end), instrument
                    if arguments.get("trade_id"):
                        identity = validate_text(arguments["trade_id"], "交易标识", nonempty=True)
                        anchor_id, separator, direction = identity.rpartition(":")
                        if not separator or direction not in ("long", "short"):
                            raise ValueError("交易标识无效")
                        anchors = query.by_ids("fills", scope, {anchor_id})
                        if not anchors:
                            raise ValueError("交易起点记录不存在")
                        anchor = anchors[0][1]
                        anchor_time = int(str(anchor.get("fillTime") or anchor.get("ts"))) / 1000
                        anchor_instrument = instrument_id(validate_text(anchor.get("instId"), "交易合约", nonempty=True))
                        if instrument is not None and instrument != anchor_instrument:
                            raise ValueError("交易与合约不一致")
                        query_instrument = anchor_instrument
                        if "begin" not in arguments:
                            query_begin = max(0, anchor_time - 30 * 86400)
                        if "end" not in arguments:
                            query_end = min(now, query_begin + MAX_HISTORY_DAYS * 86400)
                    if query_end - query_begin > MAX_HISTORY_DAYS * 86400:
                        raise JournalQueryError("交易历史范围最多 180 天，请分段分析")
                    row_limit = max(100, limit * 40) if name == "get_trade_history" and not arguments.get("trade_id") else MAX_QUERY_ROWS
                    fills, truncated = query.window(
                        "fills",
                        scope,
                        int(query_begin * 1000),
                        int(query_end * 1000),
                        instrument=query_instrument,
                        limit=row_limit,
                    )
                    if truncated and name == "get_trade_review":
                        raise JournalQueryError("复盘成交记录过多，请缩小范围")
                    order_ids = {order_id for _, row in fills if isinstance(order_id := row.get("ordId"), str)}
                    orders = [row for _, row in query.by_ids("orders", scope, order_ids)]
                    trades, _ = aggregate([row for _, row in fills], (), orders)
                    selected = [
                        trade
                        for trade in sorted(trades, key=lambda row: row["start"], reverse=True)
                        if not arguments.get("trade_id") or trade["id"] == arguments["trade_id"]
                    ]
                    has_more = truncated or len(selected) > limit
                    if name == "get_trade_history":
                        selected = selected[:limit]
                    elif len(selected) > limit:
                        raise JournalQueryError("复盘交易过多，请缩小范围")
                    selected_ids = {trade["id"] for trade in selected}
                    selected_orders = {
                        order_id
                        for trade in selected
                        for order_id in trade["order_ids"]
                        if isinstance(order_id, str)
                    }
                    notes = dict(query.by_ids("journal_note", scope, selected_ids))
                    local = {
                        row.get("order_id"): row
                        for _, row in query.by_ids("local_order", scope, selected_orders)
                    }
                    bills = []
                    for selected_instrument in {trade["instrument"] for trade in selected}:
                        relevant = [trade for trade in selected if trade["instrument"] == selected_instrument]
                        bill_begin = min(trade["start"] for trade in relevant)
                        bill_end = max(int(trade["end"] or query_end * 1000) for trade in relevant)
                        window_bills, bill_truncated = query.window(
                            "bills",
                            scope,
                            int(bill_begin),
                            int(bill_end),
                            instrument=selected_instrument,
                            limit=MAX_QUERY_ROWS,
                        )
                        if bill_truncated:
                            raise JournalQueryError("资金费记录过多，请缩小范围")
                        bills.extend(row for _, row in window_bills)
                    rebuilt, unassigned = aggregate([row for _, row in fills], bills, orders)
                    funded = {trade["id"]: trade for trade in rebuilt}
                    final = [funded[trade["id"]] for trade in selected if trade["id"] in funded]
                    first_by_instrument: dict[str, str] = {}
                    for trade in rebuilt:
                        first_by_instrument.setdefault(trade["instrument"], trade["id"])
                    for trade in final:
                        if (
                            first_by_instrument.get(trade["instrument"]) == trade["id"]
                            and query.has_earlier_fills(scope, trade["instrument"], trade["start"])
                        ):
                            trade["gaps"].append("查询起点之前的仓位未知，本笔归集可能不完整")
                            trade["incomplete"], trade["status"] = True, "incomplete"
                        recorded = [local[order_id] for order_id in trade["order_ids"] if order_id in local]
                        note = notes.get(trade["id"], {})
                        if not note and recorded:
                            draft = recorded[0].get("draft")
                            if isinstance(draft, dict):
                                note = {"reason": draft.get("reason", ""), "tags": draft.get("tags", "")}
                        trade["note"] = note
                        trade["recorded_context"] = recorded
                    query_meta = {"fills_read": len(fills), "truncated": truncated}
                    if name == "get_trade_history":
                        return payload({
                            "trades": final,
                            "query": query_meta,
                            "has_more": has_more,
                            "truncated": truncated,
                            "boundary_note": "仅归集查询窗口内的已知成交，开仓起点缺失时不视为完整交易",
                        })
                    return payload({
                        "range": {"begin": query_begin, "end": query_end},
                        "trades": final,
                        "statistics": summarize(final),
                        "unassigned_costs": unassigned,
                        "query": query_meta,
                        "has_more": has_more,
                        "boundary_note": "仅使用范围内已知成交；费用与统计由程序计算，缺口不补造",
                    })

            active = [True]

            def done(result: object, error: Exception | None) -> None:
                if not active[0]:
                    return
                active[0] = False
                if error is not None:
                    message = str(error) if isinstance(error, JournalQueryError) else "读取交易历史失败，请缩小范围或先同步"
                    callback(ToolResult.failure(message))
                    return
                if not isinstance(result, dict):
                    callback(ToolResult.failure("交易历史结果无效"))
                    return
                try:
                    data = validate_payload(result)
                except ValueError:
                    callback(ToolResult.failure("交易历史结果无效"))
                    return
                callback(ToolResult(True, time.time(), "coinpilot_journal", "historical", ("盈亏与费用由程序计算",), data))

            job = self.service.io.submit(operation, done)

            def cancel() -> None:
                active[0] = False
                self.service.io.cancel(job)

            return RequestHandle(uuid.uuid4().hex, cancel)

        return handle
