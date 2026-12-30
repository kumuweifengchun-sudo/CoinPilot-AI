"""Telegram 公开频道网页流（t.me/s/<channel>）拉取与多交易员开平仓信号解析器。

特点：
1. 零额外第三方依赖（仅标准库 html.parser + 正则 + Decimal），无需 my.telegram.org api_id 与用户登录态；
2. 同时兼容「熬鹰」（新版/旧版/多事件合并/缩略零价格/字段错位修复/全部持仓快照）与「鎏渊」（单事件 + 内嵌全部持仓快照）；
3. 所有价格、数量、保证金与杠杆统一使用 Decimal，在边界做严格校验。
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
from html.parser import HTMLParser
import re
from typing import Literal

SignalEventKind = Literal["open", "add", "reduce", "close", "leverage_update"]
SideKind = Literal["long", "short"]
MarginModeKind = Literal["cross", "isolated"]
ParserKind = Literal["auto", "aoying", "liuyuan"]

_CHANNEL_URL_PREFIX = re.compile(r"^(?:https?://)?(?:t\.me|telegram\.me)/(?:s/)?", re.I)
_CHANNEL_NAME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_]{2,63}$")
_SUBSCRIPT_ZERO_RE = re.compile(r"([+-]?)0\.0\{(\d+)\}(\d+)")
_NUM_RE = re.compile(r"[+-]?\d+(?:\.\d+)?")
_LEVER_RE = re.compile(r"(\d+(?:\.\d+)?)\s*x", re.I)
_EVENT_MARKER_RE = re.compile(r"^[🚀🚨📈📉🔧🆕📊🟢🔴]")
_FOOTER_CUT_TOKENS = (
    "👉",
    "ok交易所",
    "币安交易所",
    "bitget",
    "gate交易所",
    "gate 交易所",
    "echosync",
    "Meme 交易工具",
    "Meme 币",
    "GMGN",
    "Dobot",
    "币圈400+",
    "点击欧易币安",
    "点击订阅其它大神",
    "华尔街聚合",
    "t.me/",
    "https://",
)
_INLINE_FOOTER_RE = re.compile(r"(?:✅\s*Meme|✅点击|币圈400\+).*$")
_BINANCE_MULTIPLIER_PREFIXES = ("1000000", "10000", "1000")


def normalize_channel_username(raw: str) -> str:
    """将 https://t.me/heyue151、@heyue151 或 heyue151 规范化为小写频道用户名。"""
    cleaned = raw.strip()
    cleaned = _CHANNEL_URL_PREFIX.sub("", cleaned)
    cleaned = cleaned.lstrip("@").split("?", 1)[0].split("/", 1)[0].strip()
    if not _CHANNEL_NAME_RE.fullmatch(cleaned):
        raise ValueError(f"无效的 Telegram 公开频道用户名：{raw!r}（仅支持公开频道，如 heyue151）")
    return cleaned.lower()


def parse_decimal(raw: str | None) -> Decimal | None:
    """解析含千分位、币种后缀及缩略零记法（0.0{2}37137 -> 0.0037137）的数值。"""
    if not raw:
        return None
    text = raw.strip()
    if not text or any(tok in text for tok in ("暂不可用", "暂无", "未知")):
        return None

    def _expand_zeros(match: re.Match[str]) -> str:
        sign = match.group(1) or ""
        zeros = int(match.group(2))
        if zeros > 18:
            return match.group(0)
        return f"{sign}0.{'0' * zeros}{match.group(3)}"

    text = _SUBSCRIPT_ZERO_RE.sub(_expand_zeros, text)
    text = text.replace(",", "").replace("$", "").strip()
    match = _NUM_RE.search(text)
    if not match:
        return None
    try:
        val = Decimal(match.group(0))
    except InvalidOperation:
        return None
    return val if val.is_finite() else None


def _first_decimal(*values: Decimal | None) -> Decimal | None:
    for item in values:
        if item is not None:
            return item
    return None


@dataclass(frozen=True)
class RawChannelMessage:
    channel: str
    message_id: int
    sent_at: float
    text: str
    edited: bool = False
    forwarded: bool = False


@dataclass(frozen=True)
class ParsedTradeSignal:
    channel: str
    message_id: int
    block_index: int
    sent_at: float
    account: str
    event: SignalEventKind
    raw_symbol: str
    side: SideKind
    leverage: Decimal | None
    margin_mode: MarginModeKind
    prev_qty: Decimal | None
    qty: Decimal | None
    delta_qty: Decimal | None
    entry_price: Decimal | None
    current_price: Decimal | None
    margin_usdt: Decimal | None
    float_pnl: Decimal | None
    realized_pnl: Decimal | None
    idempotency_key: str

    def to_dict(self) -> dict[str, object]:
        return {
            "channel": self.channel,
            "message_id": self.message_id,
            "block_index": self.block_index,
            "sent_at": self.sent_at,
            "account": self.account,
            "event": self.event,
            "raw_symbol": self.raw_symbol,
            "side": self.side,
            "leverage": str(self.leverage) if self.leverage is not None else None,
            "margin_mode": self.margin_mode,
            "prev_qty": str(self.prev_qty) if self.prev_qty is not None else None,
            "qty": str(self.qty) if self.qty is not None else None,
            "delta_qty": str(self.delta_qty) if self.delta_qty is not None else None,
            "entry_price": str(self.entry_price) if self.entry_price is not None else None,
            "current_price": str(self.current_price) if self.current_price is not None else None,
            "margin_usdt": str(self.margin_usdt) if self.margin_usdt is not None else None,
            "float_pnl": str(self.float_pnl) if self.float_pnl is not None else None,
            "realized_pnl": str(self.realized_pnl) if self.realized_pnl is not None else None,
            "idempotency_key": self.idempotency_key,
        }


@dataclass(frozen=True)
class SnapshotPosition:
    raw_symbol: str
    side: SideKind
    qty: Decimal | None
    entry_price: Decimal | None
    current_price: Decimal | None
    leverage: Decimal | None


@dataclass(frozen=True)
class ParsedPositionSnapshot:
    channel: str
    message_id: int
    sent_at: float
    account: str
    positions: tuple[SnapshotPosition, ...]
    is_complete_panel: bool
    content_hash: str


@dataclass(frozen=True)
class ParseResult:
    signals: tuple[ParsedTradeSignal, ...] = ()
    snapshot: ParsedPositionSnapshot | None = None


class _PublicPreviewHTMLParser(HTMLParser):
    """解析 https://t.me/s/<channel> 页面中的消息卡片。"""

    def __init__(self, expected_channel: str) -> None:
        super().__init__(convert_charrefs=True)
        self._channel = expected_channel.lower()
        self.messages: list[RawChannelMessage] = []
        self._in_msg = False
        self._msg_depth = 0
        self._msg_id = 0
        self._msg_forwarded = False
        self._msg_edited = False
        self._msg_sent_at = 0.0
        self._in_text = False
        self._text_depth = 0
        self._text_buf: list[str] = []
        self._in_meta = False
        self._meta_depth = 0
        self._meta_buf: list[str] = []
        self._collected_text = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        cls = attr_map.get("class") or ""

        if not self._in_msg and tag == "div" and "tgme_widget_message " in f"{cls} ":
            data_post = (attr_map.get("data-post") or "").strip()
            if "/" in data_post:
                ch_part, id_part = data_post.rsplit("/", 1)
                if id_part.isdigit() and ch_part.lower() == self._channel:
                    self._in_msg = True
                    self._msg_depth = 1
                    self._msg_id = int(id_part)
                    self._msg_forwarded = False
                    self._msg_edited = False
                    self._msg_sent_at = 0.0
                    self._collected_text = ""
                    self._in_text = False
                    self._in_meta = False
            return

        if not self._in_msg:
            return

        if tag == "div":
            self._msg_depth += 1

        if tag == "div" and "tgme_widget_message_forwarded_from" in cls:
            self._msg_forwarded = True

        if tag == "div" and "tgme_widget_message_text" in cls and not self._in_text:
            self._in_text = True
            self._text_depth = 1
            self._text_buf = []
            return

        if self._in_text:
            if tag == "div":
                self._text_depth += 1
            elif tag == "br":
                self._text_buf.append("\n")

        if tag == "span" and "tgme_widget_message_meta" in cls:
            self._in_meta = True
            self._meta_depth = 1
            self._meta_buf = []
        elif self._in_meta and tag == "span":
            self._meta_depth += 1

        if tag == "time":
            raw_dt = (attr_map.get("datetime") or "").strip()
            if raw_dt:
                try:
                    dt = datetime.fromisoformat(raw_dt.replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    self._msg_sent_at = dt.timestamp()
                except ValueError:
                    pass

    def handle_endtag(self, tag: str) -> None:
        if not self._in_msg:
            return

        if self._in_text and tag == "div":
            self._text_depth -= 1
            if self._text_depth == 0:
                self._in_text = False
                self._collected_text = "".join(self._text_buf).strip()

        if self._in_meta and tag == "span":
            self._meta_depth -= 1
            if self._meta_depth == 0:
                self._in_meta = False
                meta_text = "".join(self._meta_buf).lower()
                if "edited" in meta_text:
                    self._msg_edited = True

        if tag == "div":
            self._msg_depth -= 1
            if self._msg_depth == 0:
                if self._msg_id > 0:
                    self.messages.append(
                        RawChannelMessage(
                            channel=self._channel,
                            message_id=self._msg_id,
                            sent_at=self._msg_sent_at,
                            text=self._collected_text,
                            edited=self._msg_edited,
                            forwarded=self._msg_forwarded,
                        )
                    )
                self._in_msg = False

    def handle_data(self, data: str) -> None:
        if self._in_text:
            self._text_buf.append(data)
        if self._in_meta:
            self._meta_buf.append(data)


def parse_public_channel_html(channel: str, html: str) -> list[RawChannelMessage]:
    """从 https://t.me/s/<channel> 的 HTML 中提取按 message_id 升序排列的消息列表。"""
    norm = normalize_channel_username(channel)
    parser = _PublicPreviewHTMLParser(norm)
    parser.feed(html)
    # 同一 message_id 仅保留最后一条（防御重复节点）
    by_id: dict[int, RawChannelMessage] = {}
    for item in parser.messages:
        by_id[item.message_id] = item
    return [by_id[mid] for mid in sorted(by_id)]


def _normalize_account_header(first_line: str) -> tuple[str | None, Literal["aoying", "liuyuan"] | None]:
    line = first_line.strip()
    if line in ("【熬鹰币安实盘】", "熬鹰交易信号", "【熬鹰资本】", "熬鹰资本】", "熬鹰当前全部持仓"):
        return "熬鹰币安实盘", "aoying"
    if line == "【熬鹰OKX实盘】":
        return "熬鹰OKX实盘", "aoying"
    if line == "【熬鹰FOMO合约实盘】":
        return "熬鹰FOMO合约实盘", "aoying"
    if line == "【予与实盘】":
        return "予与实盘", "aoying"
    if line == "【大夫实盘监控】":
        return "大夫实盘监控", "aoying"
    if "鎏渊" in line and "实盘" in line:
        return "鎏渊币安实盘", "liuyuan"
    return None, None


def _strip_footer_lines(lines: list[str]) -> list[str]:
    result: list[str] = []
    for raw in lines:
        cleaned = _INLINE_FOOTER_RE.sub("", raw).strip()
        if not cleaned:
            continue
        if any(tok in cleaned for tok in _FOOTER_CUT_TOKENS):
            break
        result.append(cleaned)
    return result


def _classify_aoying_event(header_line: str) -> SignalEventKind | None:
    if "已经休息" in header_line:
        return None
    if "新开仓" in header_line or "大佬开仓了" in header_line:
        return "open"
    if "平仓" in header_line:
        return "close"
    if "加仓" in header_line:
        return "add"
    if "减仓" in header_line:
        return "reduce"
    if "修改了杠杆" in header_line or "持仓更新" in header_line or "仓位实时更新" in header_line:
        return "leverage_update"
    return None


def _parse_side(raw: str) -> SideKind | None:
    if "多" in raw or "LONG" in raw.upper():
        return "long"
    if "空" in raw or "SHORT" in raw.upper():
        return "short"
    return None


def _parse_margin_mode(raw: str) -> MarginModeKind:
    return "isolated" if "逐仓" in raw else "cross"


def _parse_aoying_snapshot(msg: RawChannelMessage, account: str, lines: list[str]) -> ParsedPositionSnapshot:
    clean = _strip_footer_lines(lines)
    positions: list[SnapshotPosition] = []
    cur_sym = ""
    cur_side: SideKind | None = None
    cur_qty: Decimal | None = None
    cur_entry: Decimal | None = None
    cur_price: Decimal | None = None
    cur_lev: Decimal | None = None
    is_panel = False

    def _flush() -> None:
        nonlocal cur_sym, cur_side, cur_qty, cur_entry, cur_price, cur_lev
        if cur_sym and cur_side is not None:
            positions.append(
                SnapshotPosition(
                    raw_symbol=cur_sym,
                    side=cur_side,
                    qty=cur_qty,
                    entry_price=cur_entry,
                    current_price=cur_price,
                    leverage=cur_lev,
                )
            )
        cur_sym = ""
        cur_side = None
        cur_qty = None
        cur_entry = None
        cur_price = None
        cur_lev = None

    for line in clean:
        if "持仓数量" in line or "当前无持仓" in line:
            is_panel = True
            continue
        item_match = re.match(r"^\d+\.\s*币种[：:]\s*(.*)$", line)
        if item_match:
            _flush()
            is_panel = True
            raw_sym = item_match.group(1)
            parts = [p.strip() for p in re.split(r"[|｜]", raw_sym)]
            first_tokens = parts[0].split() if parts else []
            cur_sym = first_tokens[0].upper() if first_tokens else ""
            lm = _LEVER_RE.search(raw_sym)
            cur_lev = parse_decimal(lm.group(1)) if lm else None
            continue
        if not cur_sym:
            continue
        kv = re.match(r"^(?:【([^】]+)】|([^：:]{2,10}))\s*[：:]\s*(.*)$", line)
        if not kv:
            continue
        key = (kv.group(1) or kv.group(2) or "").strip()
        val = kv.group(3).strip()
        if key in ("总保证金", "总浮动收益", "总已实现盈亏", "更新时间", "数据待核对"):
            continue
        if key == "方向":
            cur_side = _parse_side(val)
        elif key in ("持仓量", "仓位"):
            cur_qty = parse_decimal(val)
        elif key in ("开仓均价", "开仓价"):
            cur_entry = parse_decimal(val)
        elif key in ("当前价格", "当前价", "标记价格"):
            cur_price = parse_decimal(val)
    _flush()

    digest = hashlib.sha256("\n".join(clean).encode("utf-8")).hexdigest()[:24]
    return ParsedPositionSnapshot(
        channel=msg.channel,
        message_id=msg.message_id,
        sent_at=msg.sent_at,
        account=account,
        positions=tuple(positions),
        is_complete_panel=is_panel,
        content_hash=digest,
    )


def _parse_aoying_events(msg: RawChannelMessage, account: str, lines: list[str]) -> ParseResult:
    if len(lines) > 1 and ("当前全部持仓" in lines[1] or "当前全部持仓" in lines[0]):
        return ParseResult(snapshot=_parse_aoying_snapshot(msg, account, lines))

    body_lines = _strip_footer_lines(lines[1:])
    blocks: list[list[str]] = []
    for line in body_lines:
        if _EVENT_MARKER_RE.match(line):
            blocks.append([line])
        elif blocks:
            blocks[-1].append(line)

    signals: list[ParsedTradeSignal] = []
    for idx, blk in enumerate(blocks):
        ev = _classify_aoying_event(blk[0])
        if ev is None:
            continue
        fields: dict[str, str] = {}
        for line in blk[1:]:
            kv = re.match(r"^(?:【([^】]+)】|([^：:]{2,10}))\s*[：:]\s*(.*)$", line)
            if kv:
                k = (kv.group(1) or kv.group(2) or "").strip()
                fields[k] = kv.group(3).strip()

        # 兼容已知旧版字段错列修复（【仓位】含做多/做空且【保证金】为 Nx）
        if re.search(r"做[多空]", fields.get("仓位", "")) and _LEVER_RE.fullmatch(fields.get("保证金", "").strip()):
            raw_sym_line = fields.get("币种", "")
            parts = [p.strip() for p in re.split(r"[|｜]", raw_sym_line)]
            raw_sym = parts[0].upper() if parts else ""
            entry_px = parse_decimal(parts[1]) if len(parts) > 1 else None
            side = _parse_side(fields.get("仓位", ""))
            qty = parse_decimal(fields.get("开仓价"))
            float_pnl = parse_decimal(fields.get("当前价"))
            lev = parse_decimal(fields.get("保证金"))
            margin = parse_decimal(fields.get("最终收益额"))
            margin_mode = _parse_margin_mode(fields.get("最终收益额", ""))
            curr_px: Decimal | None = None
            if entry_px is not None and qty is not None and qty > 0 and float_pnl is not None and side is not None:
                sign = Decimal(1) if side == "long" else Decimal(-1)
                curr_px = entry_px + float_pnl / (sign * qty)
            prev_qty: Decimal | None = None
            realized_pnl: Decimal | None = None
        else:
            raw_sym_line = fields.get("币种", "")
            parts = [p.strip() for p in re.split(r"[|｜]", raw_sym_line)]
            first_tokens = parts[0].split() if parts else []
            raw_sym = first_tokens[0].upper() if first_tokens else ""
            if not raw_sym or raw_sym == "未知":
                continue
            lm = _LEVER_RE.search(raw_sym_line) or _LEVER_RE.search(fields.get("杠杆", ""))
            lev = parse_decimal(lm.group(1)) if lm else None
            margin_mode = _parse_margin_mode(f"{raw_sym_line} {fields.get('杠杆', '')} {fields.get('保证金', '')}")
            side = _parse_side(fields.get("方向", ""))
            prev_qty = parse_decimal(fields.get("原仓位"))
            qty = _first_decimal(
                parse_decimal(fields.get("现仓位")),
                parse_decimal(fields.get("持仓量")),
                parse_decimal(fields.get("仓位")),
                parse_decimal(fields.get("平仓数量")),
                parse_decimal(fields.get("仓位大小")),
            )
            entry_px = _first_decimal(parse_decimal(fields.get("开仓均价")), parse_decimal(fields.get("开仓价")))
            curr_px = _first_decimal(
                parse_decimal(fields.get("当前价格")),
                parse_decimal(fields.get("当前价")),
                parse_decimal(fields.get("最终标记价")),
                parse_decimal(fields.get("标记价格")),
            )
            margin = parse_decimal(fields.get("保证金"))
            float_pnl = _first_decimal(
                parse_decimal(fields.get("浮动收益")),
                parse_decimal(fields.get("收益额")),
                parse_decimal(fields.get("最终收益额")),
                parse_decimal(fields.get("最终浮动收益")),
                parse_decimal(fields.get("未实现盈亏")),
                parse_decimal(fields.get("最终盈亏额")),
            )
            realized_pnl = _first_decimal(
                parse_decimal(fields.get("已实现盈亏")),
                parse_decimal(fields.get("已实现收益")),
                parse_decimal(fields.get("最终已实现收益")),
            )

        if side is None or not raw_sym:
            continue
        delta_qty: Decimal | None = None
        if prev_qty is not None and qty is not None:
            delta_qty = abs(qty - prev_qty)
        elif ev in ("open", "close") and qty is not None:
            delta_qty = qty

        signals.append(
            ParsedTradeSignal(
                channel=msg.channel,
                message_id=msg.message_id,
                block_index=idx,
                sent_at=msg.sent_at,
                account=account,
                event=ev,
                raw_symbol=raw_sym,
                side=side,
                leverage=lev,
                margin_mode=margin_mode,
                prev_qty=prev_qty,
                qty=qty,
                delta_qty=delta_qty,
                entry_price=entry_px,
                current_price=curr_px,
                margin_usdt=margin,
                float_pnl=float_pnl,
                realized_pnl=realized_pnl,
                idempotency_key=f"tg:{msg.channel}:{msg.message_id}:{idx}",
            )
        )
    return ParseResult(signals=tuple(signals))


def _parse_liuyuan_message(msg: RawChannelMessage, account: str, lines: list[str]) -> ParseResult:
    """解析鎏渊实盘模板（支持单事件 + 同消息内嵌持仓快照，以及独立持仓快照）。"""
    clean = _strip_footer_lines(lines[1:])
    signals: list[ParsedTradeSignal] = []

    # 1. 若首条事件行匹配 🟢开仓 / 📈加仓 / 📉减仓 / 🔴平仓
    if clean:
        ev_line = clean[0]
        ev_kind: SignalEventKind | None = None
        if "开仓" in ev_line:
            ev_kind = "open"
        elif "加仓" in ev_line:
            ev_kind = "add"
        elif "减仓" in ev_line:
            ev_kind = "reduce"
        elif "平仓" in ev_line:
            ev_kind = "close"

        if ev_kind is not None:
            sym_match = re.search(r"·\s*([A-Z0-9]+)\s*永续", ev_line, re.I)
            raw_sym = sym_match.group(1).upper() if sym_match else ""
            side = _parse_side(ev_line)
            prev_qty: Decimal | None = None
            qty: Decimal | None = None
            delta_qty: Decimal | None = None
            entry_px: Decimal | None = None
            curr_px: Decimal | None = None
            realized_pnl: Decimal | None = None

            for line in clean[1:]:
                if line.startswith("当前持仓") or line.startswith("【持仓数量】"):
                    break
                if "【原仓位】" in line and "【现仓位】" in line:
                    m_prev = re.search(r"【原仓位】\s*([^→]+)", line)
                    m_now = re.search(r"【现仓位】\s*(.+)", line)
                    prev_qty = parse_decimal(m_prev.group(1)) if m_prev else None
                    qty = parse_decimal(m_now.group(1)) if m_now else None
                elif "【加仓量】" in line or "【减仓量】" in line or "【平仓量】" in line or "【开仓量】" in line:
                    m_val = re.search(r"】\s*(.+)", line)
                    delta_qty = parse_decimal(m_val.group(1)) if m_val else None
                    if ev_kind in ("open", "close") and qty is None:
                        qty = delta_qty
                elif "【本次加仓均价】" in line or "【本次平仓均价】" in line or "【本次开仓均价】" in line or "【本次减仓均价】" in line:
                    m_val = re.search(r"】\s*(.+)", line)
                    curr_px = parse_decimal(m_val.group(1)) if m_val else None
                elif "【加仓后持仓均价】" in line or "【平仓前持仓均价】" in line or "【持仓均价】" in line or "【开仓均价】" in line:
                    m_val = re.search(r"】\s*(.+)", line)
                    entry_px = parse_decimal(m_val.group(1)) if m_val else None
                elif "【本次已实现盈亏】" in line:
                    m_val = re.search(r"】\s*(.+)", line)
                    realized_pnl = parse_decimal(m_val.group(1)) if m_val else None

            if raw_sym and side is not None:
                signals.append(
                    ParsedTradeSignal(
                        channel=msg.channel,
                        message_id=msg.message_id,
                        block_index=0,
                        sent_at=msg.sent_at,
                        account=account,
                        event=ev_kind,
                        raw_symbol=raw_sym,
                        side=side,
                        leverage=None,
                        margin_mode="cross",
                        prev_qty=prev_qty,
                        qty=qty,
                        delta_qty=delta_qty,
                        entry_price=entry_px or curr_px,
                        current_price=curr_px or entry_px,
                        margin_usdt=None,
                        float_pnl=None,
                        realized_pnl=realized_pnl,
                        idempotency_key=f"tg:{msg.channel}:{msg.message_id}:0",
                    )
                )

    # 2. 解析内嵌或独立的「当前持仓 · N 个」/「当前全部持仓」面板
    snap_start = -1
    for i, line in enumerate(clean):
        if line.startswith("当前持仓") or "当前全部持仓" in line or line.startswith("【持仓数量】"):
            snap_start = i
            break

    snapshot: ParsedPositionSnapshot | None = None
    if snap_start >= 0:
        snap_lines = clean[snap_start:]
        snap_positions: list[SnapshotPosition] = []
        cur_sym = ""
        cur_side: SideKind | None = None
        cur_qty: Decimal | None = None
        cur_entry: Decimal | None = None
        cur_price: Decimal | None = None
        cur_lev: Decimal | None = None

        def _flush_snap() -> None:
            nonlocal cur_sym, cur_side, cur_qty, cur_entry, cur_price, cur_lev
            if cur_sym and cur_side is not None:
                snap_positions.append(
                    SnapshotPosition(
                        raw_symbol=cur_sym,
                        side=cur_side,
                        qty=cur_qty,
                        entry_price=cur_entry,
                        current_price=cur_price,
                        leverage=cur_lev,
                    )
                )
            cur_sym = ""
            cur_side = None
            cur_qty = None
            cur_entry = None
            cur_price = None
            cur_lev = None

        for line in snap_lines[1:]:
            if line.startswith("【账户保证金】") or line.startswith("【总浮动收益】"):
                break
            hdr = re.match(r"^([A-Z0-9]+)(?:\s*永续)?\s*·\s*(做?[多空])", line, re.I)
            if hdr:
                _flush_snap()
                cur_sym = hdr.group(1).upper()
                cur_side = _parse_side(hdr.group(2))
                continue
            if not cur_sym:
                continue
            m_qty = re.search(r"【持仓量】\s*([^·]+)", line)
            if m_qty:
                cur_qty = parse_decimal(m_qty.group(1))
            m_epx = re.search(r"【持仓均价】\s*([^·]+)", line)
            if m_epx:
                cur_entry = parse_decimal(m_epx.group(1))
            m_mpx = re.search(r"【标记价格】\s*([^·]+)", line)
            if m_mpx:
                cur_price = parse_decimal(m_mpx.group(1))
            m_lev = re.search(r"【实际杠杆】\s*([^·]+)", line)
            if m_lev:
                cur_lev = parse_decimal(m_lev.group(1))
        _flush_snap()

        # 若信号中杠杆缺失，从同消息内嵌快照补齐该品种杠杆
        if signals and snap_positions:
            lev_map = {(sp.raw_symbol, sp.side): sp.leverage for sp in snap_positions if sp.leverage is not None}
            updated: list[ParsedTradeSignal] = []
            for sig in signals:
                if sig.leverage is None and (sig.raw_symbol, sig.side) in lev_map:
                    updated.append(
                        ParsedTradeSignal(
                            channel=sig.channel,
                            message_id=sig.message_id,
                            block_index=sig.block_index,
                            sent_at=sig.sent_at,
                            account=sig.account,
                            event=sig.event,
                            raw_symbol=sig.raw_symbol,
                            side=sig.side,
                            leverage=lev_map[(sig.raw_symbol, sig.side)],
                            margin_mode=sig.margin_mode,
                            prev_qty=sig.prev_qty,
                            qty=sig.qty,
                            delta_qty=sig.delta_qty,
                            entry_price=sig.entry_price,
                            current_price=sig.current_price,
                            margin_usdt=sig.margin_usdt,
                            float_pnl=sig.float_pnl,
                            realized_pnl=sig.realized_pnl,
                            idempotency_key=sig.idempotency_key,
                        )
                    )
                else:
                    updated.append(sig)
            signals = updated

        digest = hashlib.sha256("\n".join(snap_lines).encode("utf-8")).hexdigest()[:24]
        snapshot = ParsedPositionSnapshot(
            channel=msg.channel,
            message_id=msg.message_id,
            sent_at=msg.sent_at,
            account=account,
            positions=tuple(snap_positions),
            is_complete_panel=True,
            content_hash=digest,
        )

    return ParseResult(signals=tuple(signals), snapshot=snapshot)


def parse_channel_message(
    msg: RawChannelMessage,
    *,
    parser: ParserKind = "auto",
    ignore_forwarded: bool = True,
) -> ParseResult:
    """将单条 Telegram 原始消息解析为标准化开平仓信号和/或持仓快照。"""
    if (ignore_forwarded and msg.forwarded) or not msg.text.strip():
        return ParseResult()
    lines = [line.strip() for line in msg.text.splitlines() if line.strip()]
    if not lines:
        return ParseResult()

    account, detected = _normalize_account_header(lines[0])
    if account is None or detected is None:
        return ParseResult()

    mode = detected if parser == "auto" else parser
    if mode == "liuyuan":
        return _parse_liuyuan_message(msg, account, lines)
    return _parse_aoying_events(msg, account, lines)


def resolve_okx_instrument(
    raw_symbol: str,
    available_instruments: Mapping[str, Mapping[str, object]] | set[str],
) -> str | None:
    """将币安/第三方原始币种（如 BTCUSDT、1000PEPEUSDT）映射为 OKX 上实际可交易的 USDT-SWAP 合约。"""
    sym = raw_symbol.strip().upper()
    if not sym:
        return None
    if isinstance(available_instruments, Mapping):
        valid_ids = {
            str(k).upper()
            for k, v in available_instruments.items()
            if not isinstance(v, Mapping) or v.get("state", "live") == "live"
        }
    else:
        valid_ids = {str(item).upper() for item in available_instruments}

    if not re.fullmatch(r"[A-Z0-9-]+", sym):
        return None

    candidates: list[str] = []
    if sym.endswith("-USDT-SWAP"):
        base = sym[: -len("-USDT-SWAP")]
        candidates.append(sym)
    elif sym.endswith("USDT"):
        base = sym[:-4]
        candidates.append(f"{base}-USDT-SWAP")
    else:
        base = sym
        candidates.append(f"{base}-USDT-SWAP")

    # 处理币安 1000PEPEUSDT -> OKX PEPE-USDT-SWAP 乘数前缀差异
    for prefix in _BINANCE_MULTIPLIER_PREFIXES:
        if base.startswith(prefix) and len(base) > len(prefix):
            stripped = base[len(prefix) :]
            candidates.append(f"{stripped}-USDT-SWAP")
    for prefix in _BINANCE_MULTIPLIER_PREFIXES:
        candidates.append(f"{prefix}{base}-USDT-SWAP")

    for cand in candidates:
        if cand in valid_ids:
            return cand
    return None
