"""Telegram Notification Templates — Standardized HTML Templates for Forex-AI Alerts.
Wing: ops | Topic: notifications | Updated: 2026-12-11 10:29
"""
from __future__ import annotations

import html

from datetime import datetime, timezone
from typing import Any


def _get_utc_timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def format_order_entry(
    strategy_name: str,
    symbol: str,
    side: str,
    entry_price: float,
    stop_loss: float,
    take_profit: float,
    lots: float,
    risk_usd: float,
    risk_pct: float,
    level: int | str = 1,
    timestamp: str | None = None,
    extra_notes: str | None = None,
) -> str:
    """Format an order entry alert message."""
    side_normalized = side.upper().strip()
    side_icon = "🟢" if side_normalized == "BUY" else "🔴"
    ts = timestamp or _get_utc_timestamp()

    lines = [
        f"⚡ <b>LỆNH VÀO MỚI [ORDER ENTRY]</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"🎯 <b>Chiến lược:</b> <code>{html.escape(str(strategy_name))}</code>",
        f"💱 <b>Cặp tiền:</b> <code>{html.escape(str(symbol))}</code> | <b>Chiều:</b> {side_icon} <b>{html.escape(side_normalized)}</b>",
        f"📊 <b>Khối lượng:</b> <code>{lots:.2f}</code> lots",
        f"📍 <b>Giá vào:</b> <code>{entry_price:.5f}</code>",
        f"🛑 <b>Stop Loss:</b> <code>{stop_loss:.5f}</code>",
        f"🎯 <b>Take Profit:</b> <code>{take_profit:.5f}</code>",
        f"🛡️ <b>Rủi ro:</b> <code>${risk_usd:.2f}</code> (<code>{risk_pct:.2f}%</code> - Level {html.escape(str(level))})",
        f"🕒 <b>Thời gian:</b> <code>{html.escape(str(ts))}</code>",
    ]
    if extra_notes:
        lines.append(f"📝 <b>Ghi chú:</b> {html.escape(str(extra_notes))}")

    return "\n".join(lines)


def format_order_close(
    strategy_name: str,
    symbol: str,
    side: str,
    close_price: float,
    net_pnl_usd: float,
    net_pnl_r: float,
    close_reason: str,
    holding_duration: str = "0s",
    current_equity: float = 0.0,
    entry_price: float | None = None,
    timestamp: str | None = None,
) -> str:
    """Format an order closure alert message."""
    side_normalized = side.upper().strip()
    ts = timestamp or _get_utc_timestamp()

    is_profit = net_pnl_usd >= 0.0
    pnl_icon = "🟢" if is_profit else "🔴"
    pnl_str = f"+${net_pnl_usd:.2f}" if is_profit else f"-${abs(net_pnl_usd):.2f}"
    r_str = f"+{net_pnl_r:.2f}R" if net_pnl_r >= 0.0 else f"{net_pnl_r:.2f}R"

    lines = [
        f"🏁 <b>ĐÓNG LỆNH [ORDER CLOSED]</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"🎯 <b>Chiến lược:</b> <code>{html.escape(str(strategy_name))}</code>",
        f"💱 <b>Cặp tiền:</b> <code>{html.escape(str(symbol))}</code> | <b>Chiều:</b> <b>{html.escape(side_normalized)}</b>",
    ]
    if entry_price is not None:
        lines.append(f"📍 <b>Giá vào:</b> <code>{entry_price:.5f}</code> ➔ <b>Đóng:</b> <code>{close_price:.5f}</code>")
    else:
        lines.append(f"🏁 <b>Giá đóng:</b> <code>{close_price:.5f}</code>")

    lines.extend([
        f"💵 <b>Net PnL:</b> {pnl_icon} <b>{pnl_str}</b> (<code>{r_str}</code>)",
        f"🏷️ <b>Lý do đóng:</b> <code>{html.escape(str(close_reason))}</code>",
        f"⏳ <b>Thời gian giữ:</b> <code>{html.escape(str(holding_duration))}</code>",
    ])

    if current_equity > 0:
        lines.append(f"💼 <b>Equity hiện tại:</b> <code>${current_equity:,.2f}</code>")

    lines.append(f"🕒 <b>Thời gian:</b> <code>{html.escape(str(ts))}</code>")
    return "\n".join(lines)


def format_level_milestone(
    old_level: int,
    new_level: int,
    v0_capital: float,
    current_equity: float,
    growth_pct: float,
    new_risk_pct: float,
    next_threshold_equity: float | None = None,
    in_drawdown_mode: bool = False,
    timestamp: str | None = None,
) -> str:
    """Format a compounding level change milestone alert."""
    ts = timestamp or _get_utc_timestamp()
    is_upgrade = new_level >= old_level
    header_icon = "🚀" if is_upgrade else "⚠️"
    action_text = "NÂNG CẤP ĐỘ VỐN [LEVEL UP]" if is_upgrade else "HẠ CẤP ĐỘ VỐN [LEVEL DOWN]"

    lines = [
        f"{header_icon} <b>{action_text}</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"📶 <b>Cấp độ:</b> <code>Level {html.escape(str(old_level))}</code> ➔ <b><code>Level {html.escape(str(new_level))}</code></b>",
        f"🏦 <b>Vốn gốc V0:</b> <code>${v0_capital:,.2f}</code>",
        f"💼 <b>Equity hiện tại:</b> <code>${current_equity:,.2f}</code> (<b>{growth_pct:+.2f}%</b>)",
        f"🛡️ <b>Hạn mức rủi ro mới:</b> <code>{new_risk_pct:.2f}% / lệnh</code>",
    ]

    if next_threshold_equity is not None:
        lines.append(f"🎯 <b>Mục tiêu Level tiếp theo:</b> <code>${next_threshold_equity:,.2f}</code>")

    if in_drawdown_mode:
        lines.append("🚨 <b>CẢNH BÁO:</b> Hệ thống đang kích hoạt chế độ Drawdown Protection!")

    lines.append(f"🕒 <b>Thời gian:</b> <code>{html.escape(str(ts))}</code>")
    return "\n".join(lines)


def format_strategy_ranking(
    rankings: list[dict[str, Any]],
    period: str = "Tuần",
    timestamp: str | None = None,
) -> str:
    """Format periodic strategy performance ranking board."""
    ts = timestamp or _get_utc_timestamp()
    lines = [
        f"🏆 <b>BẢNG XẾP HẠNG CHIẾN LƯỢC [{html.escape(period.upper())}]</b>",
        "━━━━━━━━━━━━━━━━━━━━",
    ]

    medals = ["🥇", "🥈", "🥉"]

    for idx, item in enumerate(rankings, 1):
        medal = medals[idx - 1] if idx <= 3 else f"#{idx}"
        name = html.escape(str(item.get("strategy_name", "Unknown")))
        pnl = item.get("pnl_usd", 0.0)
        winrate = item.get("winrate_pct", 0.0)
        pf = item.get("profit_factor", 0.0)
        trades = html.escape(str(item.get("total_trades", 0)))
        pnl_str = f"+${pnl:.2f}" if pnl >= 0 else f"-${abs(pnl):.2f}"

        lines.append(
            f"{medal} <b>{name}</b>: <code>{pnl_str}</code> | WR: <code>{winrate:.1f}%</code> | PF: <code>{pf:.2f}</code> ({trades} trades)"
        )

    if not rankings:
        lines.append("<i>Chưa có dữ liệu giao dịch trong kỳ này.</i>")

    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append(f"🕒 <b>Thời gian:</b> <code>{html.escape(str(ts))}</code>")
    return "\n".join(lines)


def format_weekly_report(
    start_equity: float,
    end_equity: float,
    weekly_pnl_usd: float,
    weekly_pnl_pct: float,
    total_trades: int,
    winrate_pct: float,
    profit_factor: float,
    max_drawdown_pct: float,
    open_orders_count: int = 0,
    week_label: str = "",
    timestamp: str | None = None,
) -> str:
    """Format weekly summary performance report."""
    ts = timestamp or _get_utc_timestamp()
    pnl_icon = "🟢" if weekly_pnl_usd >= 0 else "🔴"
    pnl_str = f"+${weekly_pnl_usd:,.2f}" if weekly_pnl_usd >= 0 else f"-${abs(weekly_pnl_usd):,.2f}"
    pct_str = f"+{weekly_pnl_pct:.2f}%" if weekly_pnl_pct >= 0 else f"{weekly_pnl_pct:.2f}%"

    compliance_icon = "✅" if open_orders_count == 0 else "⚠️"
    compliance_text = (
        "ĐÃ ĐÓNG TẤT CẢ (FLAT)"
        if open_orders_count == 0
        else f"CÒN {html.escape(str(open_orders_count))} LỆNH MỞ (CẢNH BÁO)"
    )

    week = html.escape(str(week_label)) if week_label else "[WEEKLY REPORT]"
    header = f"📅 <b>BÁO CÁO TỔNG KẾT TUẦN {week}</b>"

    lines = [
        header,
        "━━━━━━━━━━━━━━━━━━━━",
        f"💼 <b>Equity:</b> <code>${start_equity:,.2f}</code> ➔ <code>${end_equity:,.2f}</code>",
        f"📊 <b>PnL Tuần:</b> {pnl_icon} <b>{pnl_str}</b> (<code>{pct_str}</code>)",
        f"🔢 <b>Tổng lệnh:</b> <code>{html.escape(str(total_trades))}</code> | <b>Winrate:</b> <code>{winrate_pct:.1f}%</code>",
        f"⚖️ <b>Profit Factor:</b> <code>{profit_factor:.2f}</code> | <b>Max DD:</b> <code>{max_drawdown_pct:.2f}%</code>",
        f"🔒 <b>Tuân thủ cuối tuần:</b> {compliance_icon} <b>{compliance_text}</b>",
        f"🕒 <b>Thời gian:</b> <code>{html.escape(str(ts))}</code>",
    ]
    return "\n".join(lines)
