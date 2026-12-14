"""MT5 client — adapter doc du lieu va dat lenh qua IMT5Transport.

Transport duoc chon ro rang theo config.mt5_engine (PLAT-M08):
docker/wine (mt5linux RPyC, Linux), external (managed RPyC),
native (MetaTrader5 package, Windows). Khong fallback silent.
Wing: mt5 | Topic: client | Updated: 2026-11-01 19:40
"""

from __future__ import annotations

import io
import json
from contextlib import redirect_stdout
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any

try:
    import rpyc
except ImportError:
    rpyc = None  # type: ignore[assignment]
try:
    from mt5linux import MetaTrader5
except ImportError:  # External RPyC mode needs no local mt5linux installation.
    MetaTrader5 = Any  # type: ignore[misc,assignment]

from forex_ai.config import RuntimeConfig
from forex_ai.mt5.symbols import contract_fingerprint, validate_contract_metadata
from forex_ai.mt5.transport import IMT5Transport, MT5TransportError, transport_for_config
from forex_ai.risk.account_guard import account_fingerprint, assert_account_matches

# MetaTrader 5 SYMBOL_ORDER_MODE flag: market orders are bit 0 (value 1).
# The Python package used by mt5linux does not expose SYMBOL_ORDER_MARKET.
MT5_SYMBOL_ORDER_MARKET_BIT = 1


def plain(value: Any) -> Any:
    """Chuan hoa ve kieu Python thuan (dict/list).

    Args:
        value: Gia tri namedtuple (co `_asdict`), dataclass, dict, list/tuple, hoac vo huu.

    Returns:
        None giu nguyen; dict ve dict khoa str; list/tuple ve list; con lai tra nguyen.
    """
    if value is None:
        return None
    # Check local containers before probing attributes: RPyC netrefs answer
    # hasattr() with a remote GETATTR, which floods the Wine bridge with
    # AttributeError tracebacks for plain dicts (PERF-01).
    if isinstance(value, dict):
        return {str(k): plain(v) for k, v in value.items()}
    if is_dataclass(value):
        return {k: plain(v) for k, v in asdict(value).items()}
    asdict_method = getattr(type(value), "_asdict", None)
    if callable(asdict_method):
        return {k: plain(v) for k, v in value._asdict().items()}
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    return value


class MT5Client:
    """Thin read-first adapter around mt5linux.

    The Docker container is managed outside this class so application shutdown
    cannot accidentally remove the terminal runtime.
    """

    def __init__(self, config: RuntimeConfig, transport: IMT5Transport | None = None):
        self.config = config
        self.mt5: MetaTrader5 | None = None
        self._external_conn: Any | None = None
        # Explicit transport (PLAT-M08); None means connect() selects it
        # from config.mt5_engine via transport_for_config().
        self._transport: IMT5Transport | None = transport
        # Stable reason code of the last failed connect(), if any.
        self.last_connect_error: str | None = None

    def connect(self) -> bool:
        """Khoi tao phien MT5 theo `config.mt5_engine` qua IMT5Transport.

        Transport duoc chon ro rang boi `transport_for_config` (PLAT-M08):
        `docker`/`wine` -> DockerRPyC, `external` -> external RPyC,
        `native` -> Windows native. Engine khong biet hoac khong chay duoc
        tren platform hien tai raise MT5TransportError thay vi fallback
        sang backend khac. Loi ket noi tra False va ghi vao
        `last_connect_error`.

        Returns:
            True neu `initialize()` tra gia tri dung, nguoc lai False.
        """
        if self._transport is None:
            self._transport = transport_for_config(self.config)
        try:
            ok = bool(self._transport.connect())
        except MT5TransportError as exc:
            self.last_connect_error = exc.reason
            self.mt5 = None
            self._external_conn = None
            self._close_transport_quietly()
            return False
        except TimeoutError:
            self.last_connect_error = "MT5_CONNECT_TIMEOUT"
            self.mt5 = None
            self._external_conn = None
            self._close_transport_quietly()
            return False
        except OSError:
            self.last_connect_error = "MT5_CONNECT_OS_ERROR"
            self.mt5 = None
            self._external_conn = None
            self._close_transport_quietly()
            return False
        if not ok:
            self.last_connect_error = "MT5_INITIALIZE_FAILED"
            self.mt5 = None
            self._external_conn = None
            self._close_transport_quietly()
            return False
        self.last_connect_error = None
        # Sync legacy handles so existing callers/tests keep working.
        self.mt5 = getattr(self._transport, "mt5", None) or getattr(self._transport, "_module", None)
        self._external_conn = getattr(self._transport, "conn", None)
        return True

    def _close_transport_quietly(self) -> None:
        transport = self._transport
        if transport is not None:
            try:
                transport.close()
            except Exception:
                pass

    def close(self) -> None:
        """Dong transport MT5 va shutdown client managed (bo qua loi).

        Returns:
            None. Dat lai `_transport`, `_external_conn` va `mt5` ve None.
        """
        transport = self._transport
        self._transport = None
        if transport is not None:
            try:
                transport.close()
            except Exception:
                pass
        conn = self._external_conn
        self._external_conn = None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        mt5 = self.mt5
        self.mt5 = None
        if mt5 is not None:
            try:
                mt5.shutdown()
            except Exception:
                pass

    def _require(self) -> MetaTrader5:
        if self.mt5 is None:
            raise RuntimeError("managed MT5 client is not connected")
        return self.mt5

    def version(self) -> Any:
        """Lay thong tin phien ban MT5 da chuan hoa.

        Returns:
            Ket qua `mt5.version()` sau `plain()`.
        """
        return plain(self._remote_eval("mt5.version()"))

    def _remote_eval(self, code: str) -> Any:
        if self._external_conn is not None:
            return self._external_conn.eval(code)
        if self._transport is not None:
            return self._transport.eval(code)
        mt5 = self._require()
        return mt5._container.eval(code)  # noqa: SLF001 - required workaround for mt5linux namedtuple pickling

    def verify_session(
        self,
        *,
        require_binding: bool | None = None,
        check_trading: bool = False,
        fingerprint_path: Path | None = None,
    ) -> dict[str, Any]:
        """Shared post-connect verification, identical for every transport (PLAT-M08).

        Runs the account fingerprint (risk.account_guard), the symbol
        contract (mt5.symbols) and a positions/order readback through this
        client, so Docker, external RPyC and native all prove the same
        identity, contracts and readback before any order path runs.
        Broker reconciliation (scripts/reconcile_execution.py) reads the
        same positions/orders through this client regardless of transport.

        Args:
            require_binding: None follows the account_guard rule (OBSERVE
                may stay unbound; any other mode requires a binding).
            check_trading: also require trade_mode != disabled per symbol.
            fingerprint_path: bound-fingerprint file (default per account_guard).

        Returns:
            Dict with account_fingerprint, per-symbol contract fingerprints,
            position count and the transport name.

        Raises:
            AccountBindingError: bound identity missing (when required) or
                the connected account does not match the binding.
            MT5TransportError: account/symbol unavailable or contract invalid.
        """
        account = self.account_info()
        if not account:
            raise MT5TransportError("MT5_ACCOUNT_UNAVAILABLE")
        fingerprint = account_fingerprint(account)
        require = (self.config.mode != "OBSERVE") if require_binding is None else require_binding
        assert_account_matches(account, path=fingerprint_path, require_binding=require)
        contracts: dict[str, str] = {}
        for symbol in self.config.symbols:
            info = self.symbol_info(symbol)
            if info is None:
                raise MT5TransportError(f"MT5_SYMBOL_UNAVAILABLE:{symbol}")
            ok, reason = validate_contract_metadata(info, check_trading=check_trading)
            if not ok:
                raise MT5TransportError(f"MT5_SYMBOL_CONTRACT_INVALID:{symbol}:{reason}")
            contracts[str(symbol)] = contract_fingerprint(info)
        positions = self.positions()
        return {
            "account_fingerprint": fingerprint,
            "symbols": contracts,
            "positions": len(positions),
            "transport": self._transport.name if self._transport is not None else "unknown",
        }

    def terminal_info(self) -> dict[str, Any] | None:
        """Lay thong tin terminal MT5.

        Returns:
            Dict da chuan hoa, hoac None neu remote tra None.
        """
        return self._remote_json("(lambda x: None if x is None else dict(x._asdict()))(mt5.terminal_info())")

    def account_info(self) -> dict[str, Any] | None:
        """Lay thong tin tai khoan MT5.

        Returns:
            Dict da chuan hoa, hoac None neu remote tra None.
        """
        return self._remote_json("(lambda x: None if x is None else dict(x._asdict()))(mt5.account_info())")

    def _remote_json(self, expression: str) -> Any:
        """Serialize one remote value inside Wine, then decode locally.

        RPyC netrefs of dicts make ``plain()`` probe remote attributes; sending
        a JSON string by value keeps the bridge quiet and saves round-trips
        (PERF-01).
        """
        raw = self._remote_eval(f"__import__('json').dumps({expression})")
        if not isinstance(raw, str):
            raise TypeError("MT5_REMOTE_JSON_NOT_STRING")
        return json.loads(raw)

    def _bundle_json(self, code: str) -> Any:
        """Send one pre-built JSON bundle expression and decode it locally."""
        raw = self._remote_eval(code)
        if not isinstance(raw, str):
            raise TypeError("MT5_REMOTE_JSON_NOT_STRING")
        return json.loads(raw)

    def _remote_record_list(self, expression: str) -> list[dict[str, Any]]:
        """Serialize all MT5 record attributes inside Wine before RPyC transfer.

        Remote lists/dicts otherwise expose netrefs and incur a separate
        round-trip for each item/field during plain() recursion.
        """
        raw = self._remote_eval(
            f"__import__('json').dumps((lambda rows: None if rows is None else "
            f"[dict(row._asdict()) for row in rows])({expression}))"
        )
        if not isinstance(raw, str):
            raise TypeError("MT5_REMOTE_JSON_NOT_STRING")
        values = json.loads(raw)
        if values is None:
            raise RuntimeError("MT5_RECORD_QUERY_UNAVAILABLE")
        if not isinstance(values, list) or any(not isinstance(v, dict) for v in values):
            raise ValueError("MT5_REMOTE_JSON_INVALID_RECORDS")
        return values

    @staticmethod
    def _normalize_record_times(
        records: list[dict[str, Any]],
        *,
        sec_fields: tuple[str, ...],
        msc_fields: tuple[str, ...],
    ) -> list[dict[str, Any]]:
        """Normalize positive broker server-time stamps back to UTC epoch units."""
        from forex_ai.integration.adapters import broker_utc_offset_seconds

        offset_s = broker_utc_offset_seconds()
        if offset_s == 0 or not records:
            return records
        offset_ms = offset_s * 1000
        for row in records:
            for key in sec_fields:
                val = row.get(key)
                if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
                    row[key] = int(val) - offset_s if isinstance(val, int) else float(val) - offset_s
            for key in msc_fields:
                val = row.get(key)
                if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
                    row[key] = int(val) - offset_ms if isinstance(val, int) else float(val) - offset_ms
        return records

    def positions(self) -> list[dict[str, Any]]:
        """Fetch current positions as one JSON string across RPyC."""
        records = self._remote_record_list(
            "mt5.positions_get()"
        )
        return self._normalize_record_times(
            records,
            sec_fields=("time", "time_update"),
            msc_fields=("time_msc", "time_update_msc"),
        )

    def history_deals(self, start_ts: float, end_ts: float) -> list[dict[str, Any]]:
        """Lay deal lich su trong khoang thoi gian UTC.

        Args:
            start_ts: Moc bat dau UTC (epoch giay).
            end_ts: Moc ket thuc UTC (epoch giay).

        Returns:
            Danh sach dict deal da chuan hoa timestamp ve UTC; rong neu khong co.
        """
        from forex_ai.integration.adapters import broker_utc_offset_seconds

        offset_s = broker_utc_offset_seconds()
        query_start = float(start_ts) + offset_s
        query_end = float(end_ts) + offset_s
        code = (
            "mt5.history_deals_get("
            f"datetime.datetime.fromtimestamp({query_start!r}, datetime.timezone.utc),"
            f"datetime.datetime.fromtimestamp({query_end!r}, datetime.timezone.utc))"
        )
        records = self._remote_record_list(code)
        return self._normalize_record_times(
            records,
            sec_fields=("time",),
            msc_fields=("time_msc",),
        )

    def history_orders(self, start_ts: float, end_ts: float) -> list[dict[str, Any]]:
        """Lay lenh lich su trong khoang thoi gian UTC.

        Args:
            start_ts: Moc bat dau UTC (epoch giay).
            end_ts: Moc ket thuc UTC (epoch giay).

        Returns:
            Danh sach dict lenh da chuan hoa timestamp ve UTC; rong neu khong co.
        """
        from forex_ai.integration.adapters import broker_utc_offset_seconds

        offset_s = broker_utc_offset_seconds()
        query_start = float(start_ts) + offset_s
        query_end = float(end_ts) + offset_s
        code = (
            "mt5.history_orders_get("
            f"datetime.datetime.fromtimestamp({query_start!r}, datetime.timezone.utc),"
            f"datetime.datetime.fromtimestamp({query_end!r}, datetime.timezone.utc))"
        )
        records = self._remote_record_list(code)
        return self._normalize_record_times(
            records,
            sec_fields=("time", "time_setup", "time_done", "time_expiration"),
            msc_fields=("time_msc", "time_setup_msc", "time_done_msc"),
        )

    def symbols(self) -> list[dict[str, Any]]:
        """Liet ke toan bo symbol (`mt5.symbols_get()`).

        Returns:
            Danh sach dict symbol da chuan hoa; rong neu khong co.
        """
        return self._remote_json("[dict(x._asdict()) for x in (mt5.symbols_get() or ())]")

    def symbol_names(self) -> list[dict[str, str]]:
        """Fetch only broker symbol names for strict alias resolution."""
        return self._remote_json("[{'name': x.name} for x in (mt5.symbols_get() or ())]")

    def symbol_candidates(self, bases: tuple[str, ...]) -> list[dict[str, str]]:
        """Filter likely broker aliases remotely before crossing the RPyC boundary."""
        if not bases:
            return []
        def _canonical_base(sym: str) -> str:
            upper = sym.upper()
            for sfx in ("M", "C", "SC", "PRO", "RAW", "ZERO", "_I", ".A", ".R", ".PRO"):
                if upper.endswith(sfx) and len(upper) > len(sfx) + 4:
                    return upper[:-len(sfx)]
            return upper
        search_bases = tuple(sorted({_canonical_base(b) for b in bases} | {b.upper() for b in bases}))
        if self._external_conn is not None:
            code = (
                "[{'name':x.name} for x in (mt5.symbols_get() or ()) "
                "if any(base in x.name.upper() for base in " + repr(search_bases) + ")]"
            )
            return self._remote_json(code)
        return [
            row for row in self.symbol_names()
            if any(base in str(row.get("name", "")).upper() for base in search_bases)
        ]

    def symbol_info(self, symbol: str) -> dict[str, Any] | None:
        """Lay thong tin mot symbol.

        Args:
            symbol: Ma symbol tren broker.

        Returns:
            Dict da chuan hoa, hoac None neu symbol khong ton tai.
        """
        return self._remote_json(f"(lambda x: None if x is None else dict(x._asdict()))(mt5.symbol_info({symbol!r}))")

    def tick(self, symbol: str) -> dict[str, Any] | None:
        """Lay tick moi nhat mot symbol (`mt5.symbol_info_tick()`).

        Args:
            symbol: Ma symbol tren broker.

        Returns:
            Dict tick da chuan hoa, hoac None neu khong co tick.
        """
        return self._remote_json(f"(lambda x: None if x is None else dict(x._asdict()))(mt5.symbol_info_tick({symbol!r}))")

    def ticks_bundle(self, symbols: tuple[str, ...]) -> dict[str, dict[str, Any] | None]:
        """Fetch fresh ticks for the configured universe in one small round-trip."""
        if not symbols:
            return {}
        code = (
            "__import__('json').dumps({sym:(lambda x: None if x is None else dict(x._asdict()))"
            "(mt5.symbol_info_tick(sym)) for sym in " + repr(tuple(symbols)) + "})"
        )
        try:
            return self._bundle_json(code)
        except (TypeError, ValueError, RuntimeError, AttributeError, KeyError):
            return {symbol: self.tick(symbol) for symbol in symbols}

    def scan_universe_bundle(
        self,
        symbols: tuple[str, ...],
        timeframes: dict[str, int],
        count: int = 51,
    ) -> dict[str, dict[str, Any]]:
        """Fetch info, tick and bars for all configured symbols in one round-trip."""
        if not symbols:
            return {}
        tf_items = ",".join(f"{label!r}:{int(value)!r}" for label, value in timeframes.items())
        info_fields = (
            "name", "digits", "point", "trade_contract_size", "trade_tick_size",
            "volume_min", "volume_max", "volume_step", "trade_stops_level", "trade_freeze_level",
            "trade_mode", "order_mode", "filling_mode", "expiration_mode", "currency_base", "currency_profit", "currency_margin",
        )
        code = (
            "(lambda syms,tfs,info_fields: __import__('json').dumps({sym: {"
            "'info': (lambda x: None if x is None else {k:getattr(x,k) for k in info_fields})(mt5.symbol_info(sym)),"
            "'tick': (lambda x: None if x is None else dict(x._asdict()))(mt5.symbol_info_tick(sym)),"
            "'bars': {label: (lambda rates: [] if rates is None else ["
            "{name: (row[name].item() if hasattr(row[name], 'item') else row[name]) for name in rates.dtype.names} "
            "for row in rates])"
            "(mt5.copy_rates_from_pos(sym,tf,0," + repr(int(count)) + ")) for label,tf in tfs.items()}"
            "} for sym in syms}))(" + repr(tuple(symbols)) + ",{" + tf_items + "}," + repr(info_fields) + ")"
        )
        try:
            return self._bundle_json(code)
        except (TypeError, ValueError, RuntimeError, AttributeError, KeyError):
            return {
                symbol: {
                    "info": self.symbol_info(symbol),
                    "tick": self.tick(symbol),
                    "bars": {label: self.bars(symbol, timeframe, count) for label, timeframe in timeframes.items()},
                }
                for symbol in symbols
            }

    def bars_universe_bundle(
        self,
        symbols: tuple[str, ...],
        timeframes: dict[str, int],
        count: int,
    ) -> dict[str, dict[str, list[dict[str, Any]]]]:
        """Fetch bars for all symbols/timeframes in one round-trip without ticks/info."""
        if not symbols:
            return {}
        tf_items = ",".join(f"{label!r}:{int(value)!r}" for label, value in timeframes.items())
        code = (
            "(lambda syms,tfs: __import__('json').dumps({sym:{label:(lambda rates: [] if rates is None else ["
            "{name: (row[name].item() if hasattr(row[name], 'item') else row[name]) for name in rates.dtype.names} "
            "for row in rates])"
            "(mt5.copy_rates_from_pos(sym,tf,0," + repr(int(count)) + ")) for label,tf in tfs.items()} for sym in syms}))("
            + repr(tuple(symbols)) + ",{" + tf_items + "})"
        )
        try:
            return self._bundle_json(code)
        except (TypeError, ValueError, RuntimeError, AttributeError, KeyError):
            return {
                symbol: {label: self.bars(symbol, timeframe, count) for label, timeframe in timeframes.items()}
                for symbol in symbols
            }

    def scan_bundle(self, symbol: str, timeframes: dict[str, int], count: int = 80) -> dict[str, Any]:
        """Fetch tick plus multiple timeframe bars in one remote round-trip.

        This keeps live candidate scans close to candle close instead of paying
        one RPyC request per timeframe. Managed mode falls back to local calls.
        """
        tf_items = ",".join(f"{label!r}:{int(value)!r}" for label, value in timeframes.items())
        code = (
            "(lambda tick,tfs: __import__('json').dumps({"
            "'tick': None if tick is None else dict(tick._asdict()),"
            "'bars': {label: (lambda rates: [] if rates is None else ["
            "{name: (row[name].item() if hasattr(row[name], 'item') else row[name]) for name in rates.dtype.names} "
            "for row in rates])(mt5.copy_rates_from_pos(" + repr(symbol) + ",tf,0," + repr(int(count)) + ")) "
            "for label,tf in tfs.items()}"
            "}))(mt5.symbol_info_tick(" + repr(symbol) + "),{" + tf_items + "})"
        )
        try:
            return self._bundle_json(code)
        except (TypeError, ValueError, RuntimeError, AttributeError, KeyError):
            return {
                "tick": self.tick(symbol),
                "bars": {label: self.bars(symbol, timeframe, count) for label, timeframe in timeframes.items()},
            }

    def bars_range(self, symbol: str, timeframe: int, start_ts: float, end_ts: float) -> list[dict[str, Any]]:
        """Fetch one UTC time range directly from MT5.

        This is intended for frozen research datasets where paging backward from
        the current bar is slower and more fragile than asking MT5 for the exact
        historical interval.
        """
        from forex_ai.integration.adapters import broker_utc_offset_seconds

        offset = broker_utc_offset_seconds()
        shifted_start = float(start_ts) + offset
        shifted_end = float(end_ts) + offset
        if self._external_conn is not None:
            import pickle
            dt = "__import__('datetime')"
            start_expr = f"{dt}.datetime.fromtimestamp({shifted_start!r},{dt}.timezone.utc)"
            end_expr = f"{dt}.datetime.fromtimestamp({shifted_end!r},{dt}.timezone.utc)"
            code = (
                "__import__('pickle').dumps([] if (rates := mt5.copy_rates_range("
                f"{symbol!r},{int(timeframe)!r},{start_expr},{end_expr})) is None else ["
                "(int(row['time']),float(row['open']),float(row['high']),float(row['low']),float(row['close']),"
                "int(row['tick_volume']),int(row['spread']),int(row['real_volume'])) for row in rates])"
            )
            old_timeout = self._external_conn._config.get("sync_request_timeout", 30)
            self._external_conn._config["sync_request_timeout"] = max(float(old_timeout or 0), 120.0)
            try:
                raw_bytes = self._remote_eval(code)
                compact = pickle.loads(raw_bytes) if isinstance(raw_bytes, (bytes, bytearray)) else raw_bytes
            finally:
                self._external_conn._config["sync_request_timeout"] = old_timeout
            names = ("time", "open", "high", "low", "close", "tick_volume", "spread", "real_volume")
            rows = [dict(zip(names, row, strict=True)) for row in compact]
            if offset:
                for row in rows:
                    if isinstance(row.get("time"), (int, float)) and row["time"] > 0:
                        row["time"] = int(row["time"]) - offset
            return rows
        dt_module = __import__("datetime")
        start = dt_module.datetime.fromtimestamp(shifted_start, dt_module.timezone.utc)
        end = dt_module.datetime.fromtimestamp(shifted_end, dt_module.timezone.utc)
        rates = self._require().copy_rates_range(symbol, timeframe, start, end)
        if rates is None:
            return []
        names = getattr(getattr(rates, "dtype", None), "names", None)
        if names:
            rows = [{name: plain(row[name].item() if hasattr(row[name], "item") else row[name]) for name in names} for row in rates]
        else:
            rows = plain(rates)
        if offset and isinstance(rows, list):
            for row in rows:
                if isinstance(row, dict) and isinstance(row.get("time"), (int, float)) and row["time"] > 0:
                    row["time"] = int(row["time"]) - offset
        return rows

    def bars(self, symbol: str, timeframe: int, count: int = 100, start_pos: int = 0) -> list[dict[str, Any]]:
        """Lay nen `copy_rates_from_pos` (remote hoac managed) roi chuan hoa.

        Args:
            symbol: Ma symbol.
            timeframe: Hang khung thoi gian MT5 (so nguyen).
            count: So nen can lay.
            start_pos: Vi tri bat dau (0 la nen hien tai).

        Returns:
            Danh sach dict nen; rong neu MT5 tra None.
        """
        code = (
            "(lambda rates: __import__('json').dumps([] if rates is None else ["
            "{name: (row[name].item() if hasattr(row[name], 'item') else row[name]) for name in rates.dtype.names} "
            f"for row in rates]))(mt5.copy_rates_from_pos({symbol!r},{int(timeframe)!r},{int(start_pos)!r},{int(count)!r}))"
        )
        try:
            return self._bundle_json(code)
        except (TypeError, ValueError, RuntimeError, AttributeError, KeyError):
            rates = self._require().copy_rates_from_pos(symbol, timeframe, start_pos, count)
        if rates is None:
            return []
        names = getattr(getattr(rates, "dtype", None), "names", None)
        if names:
            return [{name: plain(row[name].item() if hasattr(row[name], "item") else row[name]) for name in names} for row in rates]
        return plain(rates)

    def active_orders(self) -> list[dict[str, Any]]:
        """Liet ke lenh cho/pending (`mt5.orders_get()`).

        Returns:
            Danh sach dict lenh da chuan hoa; rong neu khong co.
        """
        return self._remote_record_list("mt5.orders_get()")

    def order_calc_profit(
        self,
        order_type: int,
        symbol: str,
        volume: float,
        price_open: float,
        price_close: float,
    ) -> float | None:
        """Tinh loi/nhuan du kien (`mt5.order_calc_profit()`).

        Args:
            order_type: Loai lenh MT5 (so nguyen).
            symbol: Ma symbol.
            volume: Khoi luong.
            price_open: Gia mo.
            price_close: Gia dong.

        Returns:
            So tien du kien dang float, hoac None neu MT5 tra None.
        """
        code = (
            "mt5.order_calc_profit("
            f"{int(order_type)!r},{symbol!r},{float(volume)!r},{float(price_open)!r},{float(price_close)!r})"
        )
        value = self._remote_eval(code)
        return None if value is None else float(value)

    def order_calc_margin(self, order_type: int, symbol: str, volume: float, price: float) -> float | None:
        """Tinh margin yeu cau (`mt5.order_calc_margin()`).

        Args:
            order_type: Loai lenh MT5 (so nguyen).
            symbol: Ma symbol.
            volume: Khoi luong.
            price: Gia mo lenh.

        Returns:
            Tien margin dang float, hoac None neu MT5 tra None.
        """
        code = f"mt5.order_calc_margin({int(order_type)!r},{symbol!r},{float(volume)!r},{float(price)!r})"
        value = self._remote_eval(code)
        return None if value is None else float(value)

    def order_check(self, request: dict[str, Any]) -> dict[str, Any] | None:
        """Kiem tra yeu cau lenh (`mt5.order_check()`) truoc khi gui.

        Args:
            request: Dict yeu cau lenh MT5 do caller dung san.

        Returns:
            Dict ket qua kiem tra da chuan hoa, hoac None neu MT5 tra None.
        """
        code = f"(lambda x: None if x is None else dict(x._asdict()))(mt5.order_check({request!r}))"
        return self._remote_json(code)

    def order_send(self, request: dict[str, Any]) -> dict[str, Any] | None:
        """Gui yeu cau lenh (`mt5.order_send()`).

        Args:
            request: Dict yeu cau lenh MT5 do caller dung san.

        Returns:
            Dict ket qua gui lenh da chuan hoa, hoac None neu MT5 tra None.
        """
        code = f"(lambda x: None if x is None else dict(x._asdict()))(mt5.order_send({request!r}))"
        return self._remote_json(code)

    def update_protection(self, request: dict[str, Any]) -> dict[str, Any] | None:
        """Submit a caller-built SL/TP modification request; no request is invented here."""
        return self.order_send(request)

    def cancel_order(self, request: dict[str, Any]) -> dict[str, Any] | None:
        """Submit a caller-built pending-order cancellation request."""
        return self.order_send(request)

    def close_position(self, request: dict[str, Any]) -> dict[str, Any] | None:
        """Submit a caller-built position-close request."""
        return self.order_send(request)

    def close_position_if_unchanged(
        self, request: dict[str, Any], *, account: tuple[int, str, str],
        position: tuple[int, str, int, float, int], max_price_change: float,
    ) -> dict[str, Any]:
        """Check live account and ticket again inside MT5 before the Owner close send."""
        from forex_ai.integration.adapters import broker_utc_offset_seconds

        quote_price = "q.bid" if position[2] == 0 else "q.ask"
        offset_ms = broker_utc_offset_seconds() * 1000
        code = (
            "(lambda a,t: {'sent':False} if a is None or t is None or "
            f"(a.login,a.server,a.currency)!={account!r} or "
            "a.margin_mode!=mt5.ACCOUNT_MARGIN_MODE_RETAIL_HEDGING or "
            "not (a.trade_allowed and a.trade_expert and t.connected and t.trade_allowed "
            "and not t.tradeapi_disabled) else "
            "(lambda ps,q: {'sent':False} if ps is None or len(ps)!=1 or "
            f"(ps[0].ticket,ps[0].symbol,ps[0].type,ps[0].volume,ps[0].identifier)!={position!r} "
            f"or q is None or not (0 <= __import__('time').time()*1000-q.time_msc+{offset_ms!r} <= 5000) "
            f"or not (0 < {quote_price} and abs({quote_price}-{request['price']!r}) <= {max_price_change!r}) else "
            "{'sent':True,'response':(lambda r: None if r is None else dict(r._asdict()))"
            f"(mt5.order_send({request!r}))}})"
            f"(mt5.positions_get(ticket={position[0]!r}),mt5.symbol_info_tick({position[1]!r})))"
            "(mt5.account_info(),mt5.terminal_info())"
        )
        outcome = self._remote_json(code)
        if not isinstance(outcome, dict):
            raise RuntimeError("OWNER_CLOSE_SEND_UNVERIFIED")
        return outcome

    def last_error(self) -> Any:
        """Lay loi MT5 gan nhat (`mt5.last_error()`).

        Returns:
            Ket qua da chuan hoa qua `plain()`.
        """
        return plain(self._remote_eval("mt5.last_error()"))

    def constants(self) -> dict[str, int]:
        """Lay nhom hang so khung gio, loai lenh/vi the va che do trade.

        Returns:
            Dict anh xa ten ngan (M1..D1, ORDER/POSITION, SYMBOL_TRADE_MODE_DISABLED, SYMBOL_ORDER_MARKET) ve so nguyen MT5.
        """
        names = (
            "TIMEFRAME_M1", "TIMEFRAME_M5", "TIMEFRAME_M15", "TIMEFRAME_M30", "TIMEFRAME_H1", "TIMEFRAME_H4", "TIMEFRAME_D1",
            "POSITION_TYPE_BUY", "POSITION_TYPE_SELL", "ORDER_TYPE_BUY", "ORDER_TYPE_SELL",
            "SYMBOL_TRADE_MODE_DISABLED",
        )
        expr = ",".join(f"{name!r}: int(getattr(mt5, {name!r}))" for name in names)
        try:
            values = self._bundle_json(f"__import__('json').dumps({{{expr}}})")
        except (TypeError, ValueError, RuntimeError, AttributeError, KeyError):
            values = {name: int(self._remote_eval(f"mt5.{name}")) for name in names}
        return {
            "M1": values["TIMEFRAME_M1"],
            "M5": values["TIMEFRAME_M5"],
            "M15": values["TIMEFRAME_M15"],
            "M30": values["TIMEFRAME_M30"],
            "H1": values["TIMEFRAME_H1"],
            "H4": values["TIMEFRAME_H4"],
            "D1": values["TIMEFRAME_D1"],
            "POSITION_TYPE_BUY": values["POSITION_TYPE_BUY"],
            "POSITION_TYPE_SELL": values["POSITION_TYPE_SELL"],
            "ORDER_TYPE_BUY": values["ORDER_TYPE_BUY"],
            "ORDER_TYPE_SELL": values["ORDER_TYPE_SELL"],
            "SYMBOL_TRADE_MODE_DISABLED": values["SYMBOL_TRADE_MODE_DISABLED"],
            "SYMBOL_ORDER_MARKET": MT5_SYMBOL_ORDER_MARKET_BIT,
        }

    def execution_constants(self) -> dict[str, int]:
        """Lay hang so hanh dong giao dich, filling, time va ma retcode.

        Returns:
            Dict ten hang so MT5 ve so nguyen; nhom bat buoc luon co, nhom tuy chon chi them khi remote co.
        """
        required_names = (
            "TRADE_ACTION_DEAL",
            "TRADE_ACTION_SLTP",
            "TRADE_ACTION_REMOVE",
            "ORDER_TYPE_BUY",
            "ORDER_TYPE_SELL",
            "ORDER_FILLING_FOK",
            "ORDER_FILLING_IOC",
            "ORDER_FILLING_RETURN",
            "ORDER_TIME_GTC",
            "TRADE_RETCODE_REQUOTE",
            "TRADE_RETCODE_REJECT",
            "TRADE_RETCODE_CANCEL",
            "TRADE_RETCODE_PLACED",
            "TRADE_RETCODE_DONE",
            "TRADE_RETCODE_DONE_PARTIAL",
            "TRADE_RETCODE_ERROR",
            "TRADE_RETCODE_TIMEOUT",
            "TRADE_RETCODE_INVALID",
            "TRADE_RETCODE_INVALID_VOLUME",
            "TRADE_RETCODE_INVALID_PRICE",
            "TRADE_RETCODE_INVALID_STOPS",
            "TRADE_RETCODE_TRADE_DISABLED",
            "TRADE_RETCODE_MARKET_CLOSED",
            "TRADE_RETCODE_NO_MONEY",
            "TRADE_RETCODE_PRICE_CHANGED",
            "TRADE_RETCODE_PRICE_OFF",
            "TRADE_RETCODE_TOO_MANY_REQUESTS",
            "TRADE_RETCODE_FROZEN",
            "TRADE_RETCODE_INVALID_FILL",
            "TRADE_RETCODE_CONNECTION",
            "TRADE_RETCODE_LIMIT_ORDERS",
            "TRADE_RETCODE_LIMIT_VOLUME",
            "TRADE_RETCODE_INVALID_ORDER",
            "TRADE_RETCODE_LIMIT_POSITIONS",
            "TRADE_RETCODE_LONG_ONLY",
            "TRADE_RETCODE_SHORT_ONLY",
            "TRADE_RETCODE_CLOSE_ONLY",
        )
        optional_names = (
            "TRADE_RETCODE_HEDGE_PROHIBITED",
            "TRADE_RETCODE_LOCKED",
            "DEAL_REASON_SL",
            "DEAL_REASON_TP",
            "TRADE_ACTION_PENDING",
            "TRADE_ACTION_REMOVE",
            "ORDER_TYPE_BUY_LIMIT",
            "ORDER_TYPE_SELL_LIMIT",
            "ORDER_TYPE_BUY_STOP",
            "ORDER_TYPE_SELL_STOP",
            "ORDER_TIME_SPECIFIED",
        )
        values = {name: int(self._remote_eval(f"mt5.{name}")) for name in required_names}
        for name in optional_names:
            value = self._remote_eval(f"getattr(mt5, '{name}', None)")
            if value is not None:
                values[name] = int(value)
        return values
