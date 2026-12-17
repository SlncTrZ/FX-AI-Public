"""MT5 Execution Engine — Structuring and validating MetaTrader 5 trade requests and responses.

Wing: execution | Topic: mt5 | Updated: 2026-11-10 12:15
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Any, Mapping

from forex_ai.execution.controller import SendOutcome
from forex_ai.execution.state import ExecutionState, OrderIntent
from forex_ai.mt5.contracts import BrokerOrder, BrokerPosition, SymbolContract, TickSnapshot

SYMBOL_FILLING_FOK_FLAG = 1
SYMBOL_FILLING_IOC_FLAG = 2


class MT5RequestError(ValueError):
    """Ngoại lệ phát sinh khi yêu cầu giao dịch MT5 không hợp lệ."""

    pass


class ProtectionDisposition(StrEnum):
    """Trạng thái đánh giá bảo vệ vị thế MT5."""

    VERIFIED = "VERIFIED"
    REPAIR = "REPAIR"
    EMERGENCY_CLOSE = "EMERGENCY_CLOSE"
    BLOCK = "BLOCK"


@dataclass(frozen=True)
class ProtectionPolicy:
    """Chính sách xử lý và khắc phục lỗi bảo vệ vị thế."""

    max_repair_attempts: int = 1
    emergency_close_on_failure: bool = True

    def __post_init__(self) -> None:
        if self.max_repair_attempts < 0:
            raise ValueError("max_repair_attempts must be >= 0")


@dataclass(frozen=True)
class MT5MarketRequestPolicy:
    """Chính sách cấu hình tham số lệnh thị trường MT5."""

    deviation_points: int
    magic: int
    comment_prefix: str = "FXAI"

    def __post_init__(self) -> None:
        if self.deviation_points < 0:
            raise ValueError("deviation_points must be >= 0")
        if self.magic < 0:
            raise ValueError("magic must be >= 0")
        if not self.comment_prefix or len(self.comment_prefix) > 10:
            raise ValueError("comment_prefix must be 1..10 characters")


def _decimal_float(value: Decimal) -> float:
    if not value.is_finite():
        raise MT5RequestError("request numeric value must be finite")
    return float(value)


def _aligned(value: Decimal, step: Decimal) -> bool:
    if step <= 0:
        return False
    quotient = value / step
    return quotient == quotient.to_integral_value()


def choose_pending_filling_mode(constants: Mapping[str, int]) -> int:
    """Pending orders require ORDER_FILLING_RETURN (MetaQuotes OrderProperties).

    Updated: 2026-12-16 10:30. IOC/FOK describe immediate market execution and
    must not be sent for TRADE_ACTION_PENDING; missing capability is fail-closed.
    """
    if "ORDER_FILLING_RETURN" not in constants:
        raise MT5RequestError("ORDER_FILLING_RETURN constant required for pending orders")
    return int(constants["ORDER_FILLING_RETURN"])


def choose_filling_mode(symbol_filling_flags: int, constants: Mapping[str, int]) -> int:
    """Xác định chế độ khớp lệnh (filling mode) phù hợp từ cờ symbol và hằng số MT5.

    Args:
        symbol_filling_flags: Cờ chế độ khớp lệnh của symbol.
        constants: Mapping các hằng số MT5 (ORDER_FILLING_IOC, ORDER_FILLING_FOK).

    Returns:
        Giá trị nguyên của chế độ khớp lệnh được chọn.
    """
    if symbol_filling_flags & SYMBOL_FILLING_IOC_FLAG:
        return int(constants["ORDER_FILLING_IOC"])
    if symbol_filling_flags & SYMBOL_FILLING_FOK_FLAG:
        return int(constants["ORDER_FILLING_FOK"])
    raise MT5RequestError("broker symbol supports neither IOC nor FOK market filling")


def intent_comment(intent_id: str, prefix: str = "FXAI") -> str:
    """Tạo chuỗi comment cho lệnh từ tiền tố và intent_id.

    Args:
        intent_id: Mã định danh của order intent.
        prefix: Tiền tố comment, mặc định "FXAI".

    Returns:
        Chuỗi comment có độ dài tối đa 31 ký tự.
    """
    return f"{prefix}:{intent_id[:18]}"[:31]


def build_market_request(
    intent: OrderIntent,
    *,
    contract: SymbolContract,
    constants: Mapping[str, int],
    policy: MT5MarketRequestPolicy,
) -> dict[str, Any]:
    """Tạo dictionary chứa thông số yêu cầu đặt lệnh thị trường MT5.

    Args:
        intent: Ý định đặt lệnh OrderIntent đã qua kiểm duyệt rủi ro.
        contract: Thông số hợp đồng của cặp tiền từ broker.
        constants: Mapping các hằng số lệnh MT5.
        policy: Chính sách cấu hình lệnh thị trường MT5MarketRequestPolicy.

    Returns:
        Dictionary chứa các trường tham số cấu hình lệnh gửi tới MT5.
    """
    if intent.state not in {ExecutionState.RISK_APPROVED, ExecutionState.PREFLIGHT_PASSED}:
        raise MT5RequestError("market request requires a risk-approved intent")
    if intent.symbol != contract.symbol:
        raise MT5RequestError("intent/contract symbol mismatch")
    if intent.side not in {"BUY", "SELL"}:
        raise MT5RequestError("unsupported intent side")
    if intent.volume <= 0:
        raise MT5RequestError("intent volume must be > 0")
    if intent.side == "BUY" and not (intent.stop_loss < intent.entry < intent.take_profit):
        raise MT5RequestError("BUY request requires SL < entry < TP")
    if intent.side == "SELL" and not (intent.take_profit < intent.entry < intent.stop_loss):
        raise MT5RequestError("SELL request requires TP < entry < SL")
    volume_step = Decimal(str(contract.volume_step))
    price_step = Decimal(str(contract.trade_tick_size or contract.point))
    if not _aligned(intent.volume - Decimal(str(contract.volume_min)), volume_step):
        raise MT5RequestError("intent volume is not aligned to broker volume step")
    if any(not _aligned(price, price_step) for price in (intent.entry, intent.stop_loss, intent.take_profit)):
        raise MT5RequestError("intent prices are not aligned to broker tick size")
    if contract.filling_mode is None:
        raise MT5RequestError("symbol filling mode unavailable")

    order_type = constants["ORDER_TYPE_BUY"] if intent.side == "BUY" else constants["ORDER_TYPE_SELL"]
    comment = intent_comment(intent.intent_id, policy.comment_prefix)
    return {
        "action": int(constants["TRADE_ACTION_DEAL"]),
        "symbol": intent.symbol,
        "volume": _decimal_float(intent.volume),
        "type": int(order_type),
        "price": _decimal_float(intent.entry),
        "sl": _decimal_float(intent.stop_loss),
        "tp": _decimal_float(intent.take_profit),
        "deviation": int(policy.deviation_points),
        "magic": int(policy.magic),
        "comment": comment,
        "type_time": int(constants["ORDER_TIME_GTC"]),
        "type_filling": choose_filling_mode(int(contract.filling_mode), constants),
    }


def build_limit_order_request(
    intent: OrderIntent,
    *,
    contract: SymbolContract,
    constants: Mapping[str, int],
    policy: MT5MarketRequestPolicy,
    expires_at_utc: datetime | None = None,
) -> dict[str, Any]:
    """Tạo dictionary cấu hình yêu cầu đặt lệnh chờ LIMIT (Buy Limit / Sell Limit) trên MT5."""
    if intent.side not in {"BUY", "SELL"}:
        raise MT5RequestError("unsupported intent side")
    if intent.volume <= 0:
        raise MT5RequestError("intent volume must be > 0")
    if intent.side == "BUY" and not (intent.stop_loss < intent.entry < intent.take_profit):
        raise MT5RequestError("BUY LIMIT request requires SL < entry < TP")
    if intent.side == "SELL" and not (intent.take_profit < intent.entry < intent.stop_loss):
        raise MT5RequestError("SELL LIMIT request requires TP < entry < SL")
    volume_step = Decimal(str(contract.volume_step))
    price_step = Decimal(str(contract.trade_tick_size or contract.point))
    if not _aligned(intent.volume - Decimal(str(contract.volume_min)), volume_step):
        raise MT5RequestError("intent volume is not aligned to broker volume step")
    if any(not _aligned(price, price_step) for price in (intent.entry, intent.stop_loss, intent.take_profit)):
        raise MT5RequestError("intent prices are not aligned to broker tick size")
    if contract.filling_mode is None:
        raise MT5RequestError("symbol filling mode unavailable")

    order_type = int(constants.get("ORDER_TYPE_BUY_LIMIT", 2)) if intent.side == "BUY" else int(constants.get("ORDER_TYPE_SELL_LIMIT", 3))
    comment = intent_comment(intent.intent_id, policy.comment_prefix)
    request: dict[str, Any] = {
        "action": int(constants.get("TRADE_ACTION_PENDING", 5)),
        "symbol": intent.symbol,
        "volume": _decimal_float(intent.volume),
        "type": order_type,
        "price": _decimal_float(intent.entry),
        "sl": _decimal_float(intent.stop_loss),
        "tp": _decimal_float(intent.take_profit),
        "deviation": int(policy.deviation_points),
        "magic": int(policy.magic),
        "comment": comment,
        "type_time": int(constants.get("ORDER_TIME_GTC", 0)),
        "type_filling": choose_pending_filling_mode(constants),
    }
    if expires_at_utc is not None:
        if expires_at_utc.tzinfo is None or expires_at_utc.utcoffset() is None:
            raise MT5RequestError("EXPIRATION_TIMEZONE_REQUIRED")
        # API constants are not broker capabilities. Bit 4 is SYMBOL_EXPIRATION_SPECIFIED.
        if (contract.expiration_mode is None or not contract.expiration_mode & 4
                or "ORDER_TIME_SPECIFIED" not in constants):
            raise MT5RequestError("SYMBOL_EXPIRATION_SPECIFIED_UNAVAILABLE")
        request["type_time"] = int(constants["ORDER_TIME_SPECIFIED"])
        from forex_ai.integration.adapters import broker_utc_offset_seconds

        broker_expiry = expires_at_utc + timedelta(seconds=broker_utc_offset_seconds())
        request["expiration"] = int(broker_expiry.timestamp())
    return request


def build_smart_trade_request(
    intent: OrderIntent,
    *,
    contract: SymbolContract,
    tick: TickSnapshot,
    constants: Mapping[str, int],
    policy: MT5MarketRequestPolicy,
    prefer_limit: bool = False,
    expires_at_utc: datetime | None = None,
) -> dict[str, Any]:
    """Tự động xây dựng request Market Order hoặc Pending Limit Order:
    - Nếu prefer_limit=True:
      + BUY: Nếu current ask > limit_price -> đặt BUY LIMIT chờ giá hồi về. Nếu ask <= limit_price -> khớp ngay DEAL.
      + SELL: Nếu current bid < limit_price -> đặt SELL LIMIT chờ giá hồi về. Nếu bid >= limit_price -> khớp ngay DEAL.
    - Nếu prefer_limit=False: gửi Market Order DEAL thông thường.
    """
    if prefer_limit:
        ask = Decimal(str(tick.ask))
        bid = Decimal(str(tick.bid))
        if intent.side == "BUY" and ask > intent.entry:
            return build_limit_order_request(
                intent, contract=contract, constants=constants, policy=policy, expires_at_utc=expires_at_utc
            )
        elif intent.side == "SELL" and bid < intent.entry:
            return build_limit_order_request(
                intent, contract=contract, constants=constants, policy=policy, expires_at_utc=expires_at_utc
            )

    return build_market_request(intent, contract=contract, constants=constants, policy=policy)


def build_protection_request(
    position: BrokerPosition,
    *,
    stop_loss: Decimal,
    take_profit: Decimal,
    contract: SymbolContract,
    constants: Mapping[str, int],
) -> dict[str, Any]:
    """Tạo dictionary cấu hình yêu cầu cập nhật SL/TP cho vị thế hiện tại.

    Args:
        position: Vị thế giao dịch hiện tại trên broker.
        stop_loss: Mức giá dừng lỗ (SL) mới.
        take_profit: Mức giá chốt lời (TP) mới.
        contract: Thông số hợp đồng của cặp tiền từ broker.
        constants: Mapping các hằng số lệnh MT5.

    Returns:
        Dictionary chứa các trường tham số cập nhật SL/TP gửi tới MT5.
    """
    price_step = Decimal(str(contract.trade_tick_size or contract.point))
    if position.ticket <= 0 or position.symbol != contract.symbol:
        raise MT5RequestError("position/contract mismatch")
    if not stop_loss.is_finite() or not take_profit.is_finite() or stop_loss <= 0 or take_profit <= 0:
        raise MT5RequestError("protection prices must be finite and > 0")
    if not _aligned(stop_loss, price_step) or not _aligned(take_profit, price_step):
        raise MT5RequestError("protection prices are not aligned to broker tick size")
    if position.side == "BUY" and not (stop_loss < Decimal(str(position.price_current)) < take_profit):
        raise MT5RequestError("BUY protection requires SL < current < TP")
    if position.side == "SELL" and not (take_profit < Decimal(str(position.price_current)) < stop_loss):
        raise MT5RequestError("SELL protection requires TP < current < SL")
    return {
        "action": int(constants["TRADE_ACTION_SLTP"]),
        "position": int(position.ticket),
        "symbol": position.symbol,
        "sl": _decimal_float(stop_loss),
        "tp": _decimal_float(take_profit),
    }


def build_close_request(
    position: BrokerPosition,
    *,
    tick: TickSnapshot,
    contract: SymbolContract,
    constants: Mapping[str, int],
    policy: MT5MarketRequestPolicy,
    volume: Decimal | None = None,
) -> dict[str, Any]:
    """Tạo dictionary cấu hình yêu cầu đóng vị thế (toàn bộ hoặc một phần).

    Args:
        position: Vị thế giao dịch hiện tại cần đóng.
        tick: Thông tin giá thị trường hiện tại (bid/ask).
        contract: Thông số hợp đồng của cặp tiền từ broker.
        constants: Mapping các hằng số lệnh MT5.
        policy: Chính sách cấu hình lệnh thị trường MT5MarketRequestPolicy.
        volume: Khối lượng đóng tùy chọn (nếu None sẽ đóng toàn bộ khối lượng vị thế).

    Returns:
        Dictionary chứa các trường tham số lệnh đóng vị thế gửi tới MT5.
    """
    if position.symbol != contract.symbol or tick.symbol != contract.symbol:
        raise MT5RequestError("position/tick/contract symbol mismatch")
    close_volume = Decimal(str(position.volume)) if volume is None else volume
    min_volume = Decimal(str(contract.volume_min))
    max_position_volume = Decimal(str(position.volume))
    step = Decimal(str(contract.volume_step))
    if not close_volume.is_finite() or close_volume < min_volume or close_volume > max_position_volume:
        raise MT5RequestError("invalid close volume")
    if not _aligned(close_volume - min_volume, step):
        raise MT5RequestError("close volume is not aligned to broker volume step")
    if contract.filling_mode is None:
        raise MT5RequestError("symbol filling mode unavailable")
    if position.side == "BUY":
        order_type = constants["ORDER_TYPE_SELL"]
        price = Decimal(str(tick.bid))
    elif position.side == "SELL":
        order_type = constants["ORDER_TYPE_BUY"]
        price = Decimal(str(tick.ask))
    else:
        raise MT5RequestError("unsupported position side")
    comment = f"{policy.comment_prefix}:close:{position.ticket}"[:31]
    return {
        "action": int(constants["TRADE_ACTION_DEAL"]),
        "position": int(position.ticket),
        "symbol": position.symbol,
        "volume": _decimal_float(close_volume),
        "type": int(order_type),
        "price": _decimal_float(price),
        "deviation": int(policy.deviation_points),
        "magic": int(policy.magic),
        "comment": comment,
        "type_time": int(constants["ORDER_TIME_GTC"]),
        "type_filling": choose_filling_mode(int(contract.filling_mode), constants),
    }


def build_cancel_request(
    order: BrokerOrder | int,
    *,
    symbol: str | None = None,
    constants: Mapping[str, int],
    policy: MT5MarketRequestPolicy | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    """Build deterministic MT5 pending-order cancellation request (TRADE_ACTION_REMOVE).

    Updated: 2026-11-10 12:15
    """
    if isinstance(order, BrokerOrder):
        ticket = int(order.ticket)
        resolved_symbol = order.symbol
    else:
        ticket = int(order)
        resolved_symbol = symbol or ""
    if ticket <= 0:
        raise MT5RequestError("order ticket must be > 0")
    if not resolved_symbol or not str(resolved_symbol).strip():
        raise MT5RequestError("order symbol is required")
    if "TRADE_ACTION_REMOVE" not in constants:
        raise MT5RequestError("TRADE_ACTION_REMOVE constant required")
    prefix = policy.comment_prefix if policy is not None else "FXAI"
    tag = f":{reason}" if reason else ""
    comment = f"{prefix}:cancel:{ticket}{tag}"[:31]
    request: dict[str, Any] = {
        "action": int(constants["TRADE_ACTION_REMOVE"]),
        "order": ticket,
        "symbol": str(resolved_symbol),
        "comment": comment,
    }
    if policy is not None:
        request["magic"] = int(policy.magic)
    return request


def protection_disposition(
    position: BrokerPosition,
    *,
    expected_stop_loss: Decimal,
    expected_take_profit: Decimal,
    contract: SymbolContract,
    failed_repair_attempts: int,
    policy: ProtectionPolicy,
) -> ProtectionDisposition:
    """Đánh giá trạng thái bảo vệ của vị thế so với giá kỳ vọng.

    Args:
        position: Vị thế giao dịch hiện tại.
        expected_stop_loss: Giá dừng lỗ kỳ vọng.
        expected_take_profit: Giá chốt lời kỳ vọng.
        contract: Thông số hợp đồng của cặp tiền từ broker.
        failed_repair_attempts: Số lần sửa bảo vệ đã thất bại.
        policy: Chính sách xử lý bảo vệ vị thế ProtectionPolicy.

    Returns:
        Giá trị ProtectionDisposition chỉ định hành động tiếp theo.
    """
    if failed_repair_attempts < 0:
        raise ValueError("failed_repair_attempts must be >= 0")
    point = Decimal(str(contract.trade_tick_size or contract.point))
    actual_sl = Decimal(str(position.sl))
    actual_tp = Decimal(str(position.tp))
    tolerance = point / Decimal("2")
    protected = (
        actual_sl > 0
        and actual_tp > 0
        and abs(actual_sl - expected_stop_loss) <= tolerance
        and abs(actual_tp - expected_take_profit) <= tolerance
    )
    if protected:
        return ProtectionDisposition.VERIFIED
    if failed_repair_attempts < policy.max_repair_attempts:
        return ProtectionDisposition.REPAIR
    if policy.emergency_close_on_failure:
        return ProtectionDisposition.EMERGENCY_CLOSE
    return ProtectionDisposition.BLOCK


def order_check_passed(result: dict[str, Any] | None) -> bool:
    """Kiểm tra kết quả kiểm tra lệnh (order check) từ MT5 có thành công không.

    Args:
        result: Dictionary kết quả kiểm tra lệnh từ MT5 hoặc None.

    Returns:
        True nếu kết quả không None và mã trả về (retcode) bằng 0, ngược lại False.
    """
    return result is not None and int(result.get("retcode", -1)) == 0


class MT5RetcodeClassifier:
    """Bộ phân loại mã trả về (retcode) từ MT5 sang đối tượng SendOutcome."""

    def __init__(self, constants: Mapping[str, int]):
        """Khởi tạo bộ phân loại với tập hằng số mã trả về của MT5.

        Args:
            constants: Mapping các hằng số mã retcode của MT5.
        """
        self.constants = {key: int(value) for key, value in constants.items()}
        self._unknown = {
            self.constants.get("TRADE_RETCODE_TIMEOUT", 10012),
            self.constants.get("TRADE_RETCODE_CONNECTION", 10031),
            self.constants.get("TRADE_RETCODE_LOCKED", 10028),
            self.constants.get("TRADE_RETCODE_ERROR", 10011),
        }
        self._accepted = {
            self.constants.get("TRADE_RETCODE_DONE", 10009),
            self.constants.get("TRADE_RETCODE_PLACED", 10008),
        }
        self._partial = {self.constants.get("TRADE_RETCODE_DONE_PARTIAL", 10010)}
        self._transient_reject = {
            self.constants.get("TRADE_RETCODE_REQUOTE", 10004),
            self.constants.get("TRADE_RETCODE_PRICE_CHANGED", 10020),
            self.constants.get("TRADE_RETCODE_PRICE_OFF", 10021),
            self.constants.get("TRADE_RETCODE_TOO_MANY_REQUESTS", 10024),
        }

    def classify(self, response: dict[str, Any] | None) -> SendOutcome:
        """Phân loại phản hồi MT5 thành kết quả xử lý SendOutcome.

        Args:
            response: Dictionary phản hồi từ MT5 hoặc None.

        Returns:
            Đối tượng SendOutcome thể hiện trạng thái khớp lệnh, từ chối hoặc lỗi không xác định.
        """
        if response is None:
            return SendOutcome(False, unknown=True, reason="BROKER_EMPTY_RESPONSE")
        try:
            retcode = int(response["retcode"])
        except (KeyError, TypeError, ValueError):
            return SendOutcome(False, unknown=True, reason="BROKER_MALFORMED_RESPONSE")
        order = int(response.get("order") or 0) or None
        if retcode in self._unknown:
            return SendOutcome(False, unknown=True, reason=f"MT5_RETCODE_{retcode}")
        if retcode in self._partial:
            try:
                volume = Decimal(str(response.get("volume") or "0"))
            except Exception:
                return SendOutcome(False, unknown=True, reason="BROKER_MALFORMED_PARTIAL_VOLUME")
            if not volume.is_finite() or volume < 0:
                return SendOutcome(False, unknown=True, reason="BROKER_MALFORMED_PARTIAL_VOLUME")
            return SendOutcome(
                True,
                partial=True,
                filled_volume=volume,
                broker_order_ticket=order,
                reason=f"MT5_RETCODE_{retcode}",
            )
        if retcode in self._accepted:
            return SendOutcome(
                True,
                broker_order_ticket=order,
                reason=f"MT5_RETCODE_{retcode}",
            )
        prefix = "MT5_TRANSIENT_REJECT" if retcode in self._transient_reject else "MT5_REJECT"
        return SendOutcome(False, reason=f"{prefix}_{retcode}")
