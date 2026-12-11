import argparse
from bisect import bisect_right
import json
import math
import random
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from forex_ai.strategy.contracts import Candle
from forex_ai.market.indicators import atr
from forex_ai.market.scoring_matrix import evaluate_scoring_matrix, SCORING_MIN_BARS

PARQUET_DIR = Path('/home/dinhtc/fx-data/parquet')



def load_candles_slice(parquet_path: Path, start_day_idx: int, end_day_idx: int):
    df = pd.read_parquet(parquet_path)
    df['date_str'] = df['datetime'].dt.strftime('%Y-%m-%d')
    unique_dates = sorted(list(df['date_str'].unique()))
    target_dates = unique_dates[start_day_idx:] if end_day_idx == 0 else unique_dates[start_day_idx:end_day_idx]
    sub_df = df[df['date_str'].isin(target_dates)].copy()
    return [
        Candle(
            time_utc=r.datetime.to_pydatetime(),
            open=float(r.open),
            high=float(r.high),
            low=float(r.low),
            close=float(r.close),
            volume=float(r.tick_volume),
        )
        for r in sub_df.itertuples(index=False)
    ], target_dates


def is_in_red_news_blackout(c, a):
    dt = c.time_utc
    if dt.weekday() in (2, 3, 4) and 12 <= dt.hour < 14:
        return True
    if dt.weekday() == 2 and (18 <= dt.hour < 20 or (dt.hour == 17 and dt.minute >= 30)):
        return True
    return False


def simulate_3tier_dca(candles, start_idx, side, entry_bid, atr_m15, spread_usd, target_r=1.5, max_bars=60):
    """Derive win from rounded net R; legacy fills unchanged, 2026-11-07 17:37."""
    entry_1 = entry_bid + spread_usd if side == 'BUY' else entry_bid
    step = 1.2 * atr_m15
    emergency_sl_dist = 3.2 * atr_m15
    tp_dist_seed = target_r * 1.4 * atr_m15

    orders = [(1, entry_1, 1.0)]
    end_idx = min(len(candles), start_idx + max_bars)

    for idx in range(start_idx, end_idx):
        c = candles[idx]
        if side == 'BUY':
            if entry_1 - c.low >= emergency_sl_dist:
                exit_price = entry_1 - emergency_sl_dist
                tot_pnl = sum(v * (exit_price - e) for _, e, v in orders)
                net_r = round(tot_pnl / (1.4 * atr_m15) - 0.15, 3)
                return net_r > 0, net_r, len(orders), idx - start_idx + 1
        else:
            if (c.high + spread_usd) - entry_1 >= emergency_sl_dist:
                exit_price = entry_1 + emergency_sl_dist
                tot_pnl = sum(v * (e - exit_price) for _, e, v in orders)
                net_r = round(tot_pnl / (1.4 * atr_m15) - 0.15, 3)
                return net_r > 0, net_r, len(orders), idx - start_idx + 1

        tot_vol = sum(v for _, _, v in orders)
        if len(orders) == 1:
            if side == 'BUY' and c.high >= entry_1 + tp_dist_seed:
                net_r = round(tp_dist_seed / (1.4 * atr_m15) - 0.05, 3)
                return net_r > 0, net_r, 1, idx - start_idx + 1
            elif side == 'SELL' and c.low + spread_usd <= entry_1 - tp_dist_seed:
                net_r = round(tp_dist_seed / (1.4 * atr_m15) - 0.05, 3)
                return net_r > 0, net_r, 1, idx - start_idx + 1
        else:
            be_price = sum(e * v for _, e, v in orders) / tot_vol
            basket_tp = be_price + (0.35 * atr_m15) if side == 'BUY' else be_price - (0.35 * atr_m15)
            if side == 'BUY' and c.high >= basket_tp:
                net_pnl = sum(v * (basket_tp - e) for _, e, v in orders)
                net_r = round(net_pnl / (1.4 * atr_m15) - 0.10, 3)
                return net_r > 0, net_r, len(orders), idx - start_idx + 1
            elif side == 'SELL' and c.low + spread_usd <= basket_tp:
                net_pnl = sum(v * (e - (basket_tp + spread_usd)) for _, e, v in orders)
                net_r = round(net_pnl / (1.4 * atr_m15) - 0.10, 3)
                return net_r > 0, net_r, len(orders), idx - start_idx + 1

        if len(orders) == 1:
            if side == 'BUY' and c.low <= entry_1 - step:
                orders.append((2, entry_1 - step, 1.0))
            elif side == 'SELL' and c.high + spread_usd >= entry_1 + step:
                orders.append((2, entry_1 + step, 1.0))
        elif len(orders) == 2:
            if side == 'BUY' and c.low <= entry_1 - (2.0 * step):
                orders.append((3, entry_1 - (2.0 * step), 1.2))
            elif side == 'SELL' and c.high + spread_usd >= entry_1 + (2.0 * step):
                orders.append((3, entry_1 + (2.0 * step), 1.2))

    last_c = candles[end_idx - 1]
    net_pnl = (
        sum(v * (last_c.close - e) for _, e, v in orders)
        if side == 'BUY'
        else sum(v * (e - (last_c.close + spread_usd)) for _, e, v in orders)
    )
    net_r = round(net_pnl / (1.4 * atr_m15) - 0.10, 3)
    return net_r > 0, net_r, len(orders), end_idx - start_idx


def build_sample_windows(xau_dates, btc_dates, sessions_per_sample=200):
    """Three non-overlapping UTC calendar intervals anchored on XAU sessions.

    XAU defines the 200-session segment *boundaries*, not the days allowed for
    BTC signals. Each interval includes every calendar day, including weekends.
    The last interval remains open through the latest available BTC/XAU day.
    """
    xau_days = sorted(set(xau_dates))
    if sessions_per_sample < 1 or len(xau_days) < 3 * sessions_per_sample:
        raise ValueError('Insufficient XAU session days for three disjoint samples')
    if not btc_dates:
        raise ValueError('Missing BTC calendar data')
    selected = xau_days[-3 * sessions_per_sample:]
    starts = [selected[0], selected[sessions_per_sample], selected[2 * sessions_per_sample]]
    end_exclusive = (datetime.strptime(max(xau_days[-1], max(btc_dates)), '%Y-%m-%d')
                     + timedelta(days=1)).strftime('%Y-%m-%d')
    ends = [starts[1], starts[2], end_exclusive]
    if not all(a < b for a, b in zip(starts, ends)):
        raise ValueError('Invalid shared sample calendar')
    return [(f'Sample_{3 - i}', starts[i], ends[i]) for i in range(3)]


def extract_trades_for_samples():
    """Single causal scan per symbol; no duplicate entries at sample borders.

    Signal eligibility is assigned to shared UTC windows before strategy
    evaluation. Warm-up and exit lookahead may cross boundaries, but outcomes
    are credited only on their EXIT event, never at signal or entry time.
    This is still an unverified OHLC scenario, not a broker-fill ledger.
    """
    xau_c, xau_days = load_candles_slice(PARQUET_DIR / 'XAUUSDm_M15.parquet', 0, 0)
    btc_c, btc_days = load_candles_slice(PARQUET_DIR / 'BTCUSDm_M15.parquet', 0, 0)
    windows = build_sample_windows(xau_days, btc_days)
    starts = [start for _, start, _ in windows]
    ends = [end for _, _, end in windows]
    samples = {}
    # Preserve the exact 200 XAU anchor dates for audit metadata.
    selected_xau_days = xau_days[-600:]
    for i, (name, start, end) in enumerate(windows):
        samples[name] = ([], selected_xau_days[i * 200:(i + 1) * 200],
                         f'{start}..<{end} UTC')

    for symbol, candles, spread_pips, pt_val, threshold in (
        ('XAUUSDm', xau_c, 2.0, 0.1, 0.48),
        ('BTCUSDm', btc_c, 10.0, 1.0, 0.50),
    ):
        spread_usd = spread_pips * pt_val
        last_exit = -1
        for i in range(SCORING_MIN_BARS - 1, len(candles) - 60):
            if i < last_exit:
                continue
            cur = candles[i]
            dt = cur.time_utc
            if dt.tzinfo is None or dt.utcoffset() is None:
                raise ValueError(f'Naive timestamp in {symbol} candles')
            date_str = dt.astimezone(timezone.utc).strftime('%Y-%m-%d')
            window_idx = bisect_right(starts, date_str) - 1
            if window_idx < 0 or date_str >= ends[window_idx]:
                continue
            if not 7 <= dt.astimezone(timezone.utc).hour < 20:
                continue
            bars = candles[i - SCORING_MIN_BARS + 1:i + 1]
            a = atr(bars, 14)
            if a <= 0 or is_in_red_news_blackout(cur, a):
                continue
            rb = evaluate_scoring_matrix(bars, 'BUY', cur.close, a, threshold=threshold)
            rs = evaluate_scoring_matrix(bars, 'SELL', cur.close, a, threshold=threshold)
            side = ('BUY' if rb.action == 'CONFIRMED_BUY'
                    else 'SELL' if rs.action == 'CONFIRMED_SELL' else None)
            if side is None:
                continue

            win, pnl_r, tiers, dur = simulate_3tier_dca(
                candles, i + 1, side, cur.close, a, spread_usd, target_r=1.5,
            )
            last_exit = i + dur + 1
            entry_time = candles[i + 1].time_utc
            exit_time = candles[min(len(candles) - 1, i + dur)].time_utc
            if not entry_time <= exit_time:
                raise AssertionError(f'Non-causal trade timeline: {symbol}')
            exit_day = exit_time.astimezone(timezone.utc).strftime('%Y-%m-%d')
            exit_window_idx = bisect_right(starts, exit_day) - 1
            if exit_window_idx < 0 or exit_day >= ends[exit_window_idx]:
                raise ValueError(f'Exit outside calendar windows: {symbol} {exit_day}')
            samples[windows[window_idx][0]][0].append({
                'time': dt, 'entry_time': entry_time, 'exit_time': exit_time,
                'date': exit_day, 'symbol': symbol, 'pnl_r': pnl_r,
                'win': win, 'duration': dur, 'tiers': tiers, 'side': side,
                'entry_sample': windows[window_idx][0],
                'exit_sample': windows[exit_window_idx][0],
            })

    for key in samples:
        samples[key][0].sort(key=lambda item: (item['entry_time'], item['symbol']))
    return samples


class GearboxEngine:

    def __init__(self, initial_equity: float = 10000.0):
        self.initial_equity = initial_equity
        self.current_equity = initial_equity
        self.cum_r = 0.0
        self.peak_r = 0.0
        self.current_gear = 3
        self.win_streak = 0
        self.gear_risks = {3: 0.0110, 2: 0.0075, 1: 0.0040}
        self.gear_executions = {3: 0, 2: 0, 1: 0}
        self.equity_peak = initial_equity
        self.equity_dd_series = []
        self.under_water_days = 0
        self.max_under_water_days = 0
        self.current_date = None

    def allocate_gear(self) -> tuple[int, float, float]:
        """Lock current gear, risk percentage, and reference equity at entry time."""
        gear = self.current_gear
        risk_pct = self.gear_risks[gear]
        self.gear_executions[gear] += 1
        return gear, risk_pct, self.current_equity

    def process_trade_exit(self, trade_r: float, trade_date: str, entry_gear: int, entry_equity: float):
        """Update equity and drawdown at exit time using locked entry gear, zero future leakage."""
        risk_pct = self.gear_risks[entry_gear]
        pnl_dollar = entry_equity * (trade_r * risk_pct)
        self.current_equity += pnl_dollar
        if self.current_equity > self.equity_peak:
            self.equity_peak = self.current_equity
            self.under_water_days = 0
        else:
            if trade_date != self.current_date:
                self.under_water_days += 1
                self.current_date = trade_date
                if self.under_water_days > self.max_under_water_days:
                    self.max_under_water_days = self.under_water_days

        eq_dd_pct = (self.equity_peak - self.current_equity) / self.equity_peak * 100.0
        self.equity_dd_series.append(eq_dd_pct)

        self.cum_r += trade_r
        if self.cum_r > self.peak_r:
            self.peak_r = self.cum_r
        r_drawdown = self.cum_r - self.peak_r

        if trade_r < 0:
            self.win_streak = 0
            if r_drawdown <= -12.0:
                self.current_gear = 1
            elif -12.0 < r_drawdown <= -6.0:
                self.current_gear = 2
        else:
            if r_drawdown == 0.0:
                self.current_gear = 3
                self.win_streak = 0
            elif r_drawdown < 0.0 and self.current_gear < 3:
                if trade_r >= 0.5:
                    self.win_streak += 1
                    if self.win_streak == 3:
                        self.current_gear = min(3, self.current_gear + 1)
                        self.win_streak = 0

    def replay_trades_causally(self, trades: list[dict]):
        """One global ENTRY/EXIT event clock, preserving locked entry sizing.

        Returns event receipts so fixed-risk and per-sample reporting reuse the
        identical ordering instead of independently sorting symbol streams.
        """
        from datetime import timezone as _utc_timezone

        events = []
        for idx, t in enumerate(trades):
            entry_t = t.get('entry_time', t['time'])
            exit_t = t.get('exit_time', entry_t)
            if (entry_t.tzinfo is None or exit_t.tzinfo is None
                    or entry_t.utcoffset() is None or exit_t.utcoffset() is None
                    or exit_t < entry_t):
                raise ValueError('Invalid noncausal or naive trade event time')
            events.append((entry_t, 0, 'ENTRY', idx, t))
            events.append((exit_t, 1, 'EXIT', idx, t))
        events.sort(key=lambda x: (x[0], x[1], x[3]))

        trade_state = {}
        event_receipts = []
        for ev_time, _, ev_type, idx, t in events:
            if ev_type == 'ENTRY':
                gear, risk_pct, eq = self.allocate_gear()
                trade_state[idx] = (gear, risk_pct, eq)
                pnl_amount = None
                dd_pct = None
            else:
                gear, risk_pct, eq = trade_state.pop(idx)
                before = self.current_equity
                exit_day = ev_time.astimezone(_utc_timezone.utc).strftime('%Y-%m-%d')
                self.process_trade_exit(t['pnl_r'], exit_day, gear, eq)
                pnl_amount = self.current_equity - before
                dd_pct = self.equity_dd_series[-1]
            event_receipts.append({
                'time': ev_time, 'event': ev_type, 'idx': idx, 'trade': t,
                'gearbox_equity': self.current_equity,
                'gearbox_realized_pnl': pnl_amount,
                'gearbox_dd_pct': dd_pct,
                'locked_gear': gear, 'locked_risk_pct': risk_pct,
                'locked_entry_equity': eq,
            })
        if trade_state:
            raise AssertionError('Unclosed event states')
        return event_receipts

    def process_trade(self, trade_r: float, trade_date: str):
        gear, risk_pct, eq = self.allocate_gear()
        self.process_trade_exit(trade_r, trade_date, gear, eq)


def run_simulation(argv=None):
    parser = argparse.ArgumentParser(description="Unverified gearbox research; explicit no-clobber output required.")
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--mc-iterations', type=int, default=1000,
                        help='Deterministic realized-sequence sensitivity iterations (not portfolio risk).')
    args = parser.parse_args(argv)
    if args.mc_iterations < 1:
        parser.error('--mc-iterations must be positive')
    out_file = args.output
    if out_file.exists():
        raise FileExistsError(out_file)
    if not out_file.parent.is_dir():
        raise FileNotFoundError(out_file.parent)
    print('Loading data and extracting chronological trade streams...')
    all_data = extract_trades_for_samples()

    print('\n====================================================================================================')
    print(' KET QUA BACKTEST NOI TIEP 600 NGAY: HOP SO 3 CAP vs CO CHE CU 0.40% CO DINH')
    print('====================================================================================================')

    engine_gearbox = GearboxEngine(initial_equity=10000.0)

    fixed_eq = 10000.0
    fixed_peak = 10000.0
    fixed_dd_series = []
    fixed_cum_r = 0.0

    sample_reports = []
    # One global causal timeline; never replay all XAU/BTC exits of one sample
    # before entries in the next while a prior position is still open.
    all_trades = []
    for key in ('Sample_3', 'Sample_2', 'Sample_1'):
        trades, _, _ = all_data[key]
        for idx, trade in enumerate(trades):
            all_trades.append({
                **trade, 'entry_sample': trade.get('entry_sample', key),
                'exit_sample': trade.get('exit_sample', key),
                'trade_id': f'{key}:{idx}',
            })
    all_trades.sort(key=lambda tr: (tr['entry_time'], tr['symbol'], tr['trade_id']))
    global_events = engine_gearbox.replay_trades_causally(all_trades)

    # Realized-trade-sequence MC ONLY: one outcome at each completed EXIT.
    daily_groups = {}
    mc_trade_ids = set()
    sample_ledger = {key: {
        'count': 0, 'gb_profit': 0.0, 'fx_profit': 0.0,
        'gb_dd': [], 'fx_dd': [],
    } for key in ('Sample_3', 'Sample_2', 'Sample_1')}
    fixed_state = {}
    execution_ledger = []
    for receipt in global_events:
        idx, t, ev_type, ev_time = (
            receipt['idx'], receipt['trade'], receipt['event'], receipt['time'],
        )
        if ev_type == 'ENTRY':
            fixed_state[idx] = fixed_eq
            continue

        eq_at_entry = fixed_state.pop(idx)
        trade_id = t['trade_id']
        if trade_id in mc_trade_ids:
            raise ValueError(f'Duplicate MC trade ID: {trade_id}')
        mc_trade_ids.add(trade_id)
        exit_date = ev_time.astimezone(timezone.utc).strftime('%Y-%m-%d')
        daily_groups.setdefault(exit_date, []).append({
            'trade_id': trade_id, 'pnl_r': t['pnl_r'],
            'exit_date': exit_date, 'symbol': t.get('symbol'),
        })

        before = fixed_eq
        fixed_eq += eq_at_entry * (t['pnl_r'] * 0.0040)
        if fixed_eq > fixed_peak:
            fixed_peak = fixed_eq
        fixed_dd_pct = (fixed_peak - fixed_eq) / fixed_peak * 100.0
        fixed_dd_series.append(fixed_dd_pct)
        fixed_cum_r += t['pnl_r']
        exit_sample = t['exit_sample']
        if exit_sample not in sample_ledger:
            raise ValueError(f'Exit outside declared sample: {trade_id}')
        bucket = sample_ledger[exit_sample]
        bucket['count'] += 1
        bucket['gb_profit'] += receipt['gearbox_realized_pnl']
        bucket['fx_profit'] += fixed_eq - before
        bucket['gb_dd'].append(receipt['gearbox_dd_pct'])
        bucket['fx_dd'].append(fixed_dd_pct)
        signal_utc = t['time'].astimezone(timezone.utc)
        execution_ledger.append({
            'trade_id': trade_id, 'symbol': t['symbol'],
            'side': t.get('side'), 'tiers': t.get('tiers'),
            'signal_time_utc': signal_utc.isoformat(),
            'entry_time_utc': t['entry_time'].astimezone(timezone.utc).isoformat(),
            'exit_time_utc': ev_time.astimezone(timezone.utc).isoformat(),
            'entry_sample': t['entry_sample'], 'exit_sample': exit_sample,
            'weekend_signal': signal_utc.weekday() >= 5,
            'duration_bars': t.get('duration'), 'pnl_r': t['pnl_r'],
            'gear_at_entry': receipt['locked_gear'],
            'risk_pct_at_entry': receipt['locked_risk_pct'],
            'gearbox_entry_equity': round(receipt['locked_entry_equity'], 5),
            'gearbox_realized_usd': round(receipt['gearbox_realized_pnl'], 5),
            'gearbox_equity_after_exit': round(receipt['gearbox_equity'], 5),
            'fixed_entry_equity': round(eq_at_entry, 5),
            'fixed_realized_usd': round(fixed_eq - before, 5),
            'fixed_equity_after_exit': round(fixed_eq, 5),
            'cost_evidence': 'UNVERIFIED_LEGACY_OHLC_SPREAD_R_CHARGES',
        })
    if fixed_state:
        raise AssertionError('Unclosed fixed-risk states')

    gb_start = fx_start = 10000.0
    for key in ('Sample_3', 'Sample_2', 'Sample_1'):
        _, _, desc = all_data[key]
        bucket = sample_ledger[key]
        gb_end = gb_start + bucket['gb_profit']
        fx_end = fx_start + bucket['fx_profit']
        sample_reports.append({
            'sample': key, 'desc': desc, 'trades_count': bucket['count'],
            'gb_start': gb_start, 'gb_end': gb_end,
            'gb_pnl_pct': (gb_end - gb_start) / gb_start * 100.0,
            'fx_start': fx_start, 'fx_end': fx_end,
            'fx_pnl_pct': (fx_end - fx_start) / fx_start * 100.0,
            'gb_max_dd_sample': max(bucket['gb_dd'], default=0.0),
            'fx_max_dd_sample': max(bucket['fx_dd'], default=0.0),
        })
        gb_start, fx_start = gb_end, fx_end
    if abs(gb_start - engine_gearbox.current_equity) > 1e-6 or abs(fx_start - fixed_eq) > 1e-6:
        raise AssertionError('Sample exit-equity reconciliation failed')

    print(
        f"{'Giai Doan':<22} | {'So Lenh':<7} | {'[Hop So 3 Cap] Balance':<24} | {'Tang Truong %':<14} | {'Max DD (%)':<10} | {'[Co Dinh 0.4%] Balance':<23} | {'Tang Truong %':<13} | {'Max DD (%)'}"
    )
    print('-' * 135)
    for r in sample_reports:
        print(
            f"{r['desc']:<22} | {r['trades_count']:<7} | ${r['gb_end']:<23.2f} | {r['gb_pnl_pct']:<+13.2f}% | {r['gb_max_dd_sample']:<9.2f}% | ${r['fx_end']:<22.2f} | {r['fx_pnl_pct']:<+12.2f}% | {r['fx_max_dd_sample']:<8.2f}%"
        )

    tot_trades_all = sum(r['trades_count'] for r in sample_reports)
    tot_gb_gain_pct = (engine_gearbox.current_equity - 10000.0) / 10000.0 * 100.0
    tot_fx_gain_pct = (fixed_eq - 10000.0) / 10000.0 * 100.0
    max_dd_gb_real = max(engine_gearbox.equity_dd_series)
    max_dd_fx_real = max(fixed_dd_series)

    print('=' * 135)
    print(
        f"{'TONG KET 600 NGAY':<22} | {tot_trades_all:<7} | ${engine_gearbox.current_equity:<23.2f} | {tot_gb_gain_pct:<+13.2f}% | {max_dd_gb_real:<9.2f}% | ${fixed_eq:<22.2f} | {tot_fx_gain_pct:<+12.2f}% | {max_dd_fx_real:<8.2f}%"
    )

    tot_execs = sum(engine_gearbox.gear_executions.values())
    p3 = (engine_gearbox.gear_executions[3] / tot_execs) * 100.0
    p2 = (engine_gearbox.gear_executions[2] / tot_execs) * 100.0
    p1 = (engine_gearbox.gear_executions[1] / tot_execs) * 100.0

    print('\n--- [3] PHAN BO THOI GIAN VAN HANH TUNG CAP SO ---')
    print(f'* So 3 (Attack  - 1.10%/R): {engine_gearbox.gear_executions[3]} lenh ({p3:.1f}%)')
    print(f'* So 2 (Defense - 0.75%/R): {engine_gearbox.gear_executions[2]} lenh ({p2:.1f}%)')
    print(f'* So 1 (Bunker  - 0.40%/R): {engine_gearbox.gear_executions[1]} lenh ({p1:.1f}%)')

    print('\n--- [4] THOI GIAN NGAM VON TOI DA (TIME UNDER WATER) ---')
    print(f'* Max Time Under Water o Mau 2: {engine_gearbox.max_under_water_days} ngay giao dich.')

    print('\n--- [2] MONTE CARLO: REALIZED-TRADE-SEQUENCE SENSITIVITY ONLY ---')
    print('NOT a causal portfolio-risk, floating-DD, margin, or tail-safety estimate.')
    unique_all_dates = sorted(daily_groups)
    mc_observations = sum(len(group) for group in daily_groups.values())
    if (mc_observations != tot_trades_all or len(mc_trade_ids) != tot_trades_all
            or len(execution_ledger) != tot_trades_all):
        raise AssertionError(f'Coverage mismatch: {mc_observations} MC / '
                             f'{len(mc_trade_ids)} IDs / {len(execution_ledger)} ledger '
                             f'vs {tot_trades_all} completed trades')
    if any(a['exit_time_utc'] > b['exit_time_utc']
           for a, b in zip(execution_ledger, execution_ledger[1:])):
        raise AssertionError('Non-monotonic EXIT ledger')
    mc_gb_max_dds = []
    mc_fx_max_dds = []

    start_mc = time.time()
    for iter_i in range(args.mc_iterations):
        rng = random.Random(iter_i + 1)
        shuffled_dates = list(unique_all_dates)
        rng.shuffle(shuffled_dates)

        mc_gb = GearboxEngine(initial_equity=10000.0)
        mc_fx_eq = 10000.0
        mc_fx_peak = 10000.0
        mc_fx_dds = []

        for d in shuffled_dates:
            for record in daily_groups[d]:
                # Exit-date block resampling deliberately discards holding/entry
                # overlap. Never interpret these drawdowns as portfolio risk.
                r_pnl = record['pnl_r']
                mc_gb.process_trade(r_pnl, d)
                mc_fx_eq *= 1.0 + (r_pnl * 0.0040)
                if mc_fx_eq > mc_fx_peak:
                    mc_fx_peak = mc_fx_eq
                mc_fx_dds.append((mc_fx_peak - mc_fx_eq) / mc_fx_peak * 100.0)

        mc_gb_max_dds.append(max(mc_gb.equity_dd_series))
        mc_fx_max_dds.append(max(mc_fx_dds))

    elapsed_mc = time.time() - start_mc
    print(f'Da hoan thanh {args.mc_iterations} realised-sequence scenarios trong {elapsed_mc:.2f}s!')

    gb_dd_p50 = float(np.percentile(mc_gb_max_dds, 50))
    gb_dd_p95 = float(np.percentile(mc_gb_max_dds, 95))
    gb_dd_p99 = float(np.percentile(mc_gb_max_dds, 99))
    gb_worst_dd = float(max(mc_gb_max_dds))

    fx_dd_p50 = float(np.percentile(mc_fx_max_dds, 50))
    fx_dd_p95 = float(np.percentile(mc_fx_max_dds, 95))
    fx_dd_p99 = float(np.percentile(mc_fx_max_dds, 99))
    fx_worst_dd = float(max(mc_fx_max_dds))

    print(f'Phan vi Max Drawdown:')
    print(f'* 50th Percentile (Trung vi): Hop So 3 Cap = {gb_dd_p50:.2f}% | Co Dinh 0.4% = {fx_dd_p50:.2f}%')
    print(f'* 95th Percentile:           Hop So 3 Cap = {gb_dd_p95:.2f}% | Co Dinh 0.4% = {fx_dd_p95:.2f}%')
    print(f'* 99th Percentile:           Hop So 3 Cap = {gb_dd_p99:.2f}% | Co Dinh 0.4% = {fx_dd_p99:.2f}%')
    print(f'* Kich Ban Xau Nhat (Worst): Hop So 3 Cap = {gb_worst_dd:.2f}% | Co Dinh 0.4% = {fx_worst_dd:.2f}%')

    years = 600 / 252.0
    cagr_gb = ((engine_gearbox.current_equity / 10000.0) ** (1.0 / years) - 1.0) * 100.0
    cagr_fx = ((fixed_eq / 10000.0) ** (1.0 / years) - 1.0) * 100.0

    calmar_gb = cagr_gb / max_dd_gb_real if max_dd_gb_real else 0.0
    calmar_fx = cagr_fx / max_dd_fx_real if max_dd_fx_real else 0.0
    ret_dd_gb = tot_gb_gain_pct / max_dd_gb_real if max_dd_gb_real else 0.0
    ret_dd_fx = tot_fx_gain_pct / max_dd_fx_real if max_dd_fx_real else 0.0

    print('\n--- [5] CHI SO CALMAR & RETURN-TO-DRAWDOWN RATIO ---')
    print(f'* Tang truong binh quan nam (CAGR): Hop So 3 Cap = +{cagr_gb:.2f}%/nam | Co Dinh 0.4% = +{cagr_fx:.2f}%/nam')
    print(f'* Return-to-DD Ratio:               Hop So 3 Cap = {ret_dd_gb:.2f}x       | Co Dinh 0.4% = {ret_dd_fx:.2f}x')
    print(f'* He So Calmar Ratio:               Hop So 3 Cap = {calmar_gb:.2f}         | Co Dinh 0.4% = {calmar_fx:.2f}')

    out_data = {
        'gearbox_final_equity': round(engine_gearbox.current_equity, 2),
        'fixed_final_equity': round(fixed_eq, 2),
        'gearbox_net_gain_pct': round(tot_gb_gain_pct, 2),
        'fixed_net_gain_pct': round(tot_fx_gain_pct, 2),
        'gearbox_real_max_dd': round(max_dd_gb_real, 2),
        'fixed_real_max_dd': round(max_dd_fx_real, 2),
        'mc_sequence_95_dd_pct': round(gb_dd_p95, 2),
        'mc_sequence_99_dd_pct': round(gb_dd_p99, 2),
        'mc_sequence_worst_dd_pct': round(gb_worst_dd, 2),
        'mc_scope': 'realized_trade_sequence_sensitivity_not_portfolio_risk',
        'mc_grouping': 'completed_trade_exit_utc_date',
        'mc_observation_count': mc_observations,
        'mc_unique_trade_count': len(mc_trade_ids),
        'mc_exit_day_counts': {d: len(records) for d, records in sorted(daily_groups.items())},
        'mc_iterations': args.mc_iterations,
        'mc_seed_rule': 'iteration_index_plus_one',
        'calendar_contract': '3x200_XAU_SESSION_UTC_INTERVALS_BTC_ALL_CALENDAR_DAYS',
        'execution_scope': 'UNVERIFIED_LEGACY_OHLC_DCA_SCENARIO_NOT_BROKER_FILLS',
        'sample_reports': sample_reports,
        'trade_ledger': execution_ledger,
        'trade_counts_by_symbol': {
            sym: sum(row['symbol'] == sym for row in execution_ledger)
            for sym in sorted({row['symbol'] for row in execution_ledger})
        },
        'btc_weekend_signal_count': sum(
            row['symbol'] == 'BTCUSDm' and row['weekend_signal']
            for row in execution_ledger
        ),
        'gear_breakdown': {'gear_3_pct': round(p3, 1), 'gear_2_pct': round(p2, 1), 'gear_1_pct': round(p1, 1)},
        'max_under_water_days': engine_gearbox.max_under_water_days,
        'calmar_ratio': round(calmar_gb, 2),
        'return_to_dd': round(ret_dd_gb, 2),
    }

    with out_file.open('x', encoding='utf-8') as f:
        json.dump(out_data, f, indent=2)
    print(f'\nDa luu toan bo ket qua vao: {out_file}')


if __name__ == '__main__':
    run_simulation()
