
import sys, math
from pathlib import Path
import numpy as np
import pandas as pd

sys.path.insert(0, '/home/dinhtc/dev/forex-ai/src')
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
    return [Candle(time_utc=r.datetime.to_pydatetime(), open=float(r.open), high=float(r.high), low=float(r.low), close=float(r.close), volume=float(r.tick_volume)) for r in sub_df.itertuples(index=False)], target_dates

def is_in_red_news_blackout(c, a):
    dt = c.time_utc
    if dt.weekday() in (2, 3, 4) and 12 <= dt.hour < 14: return True
    if dt.weekday() == 2 and (18 <= dt.hour < 20 or (dt.hour == 17 and dt.minute >= 30)): return True
    return False

def sim_rollover_scrapping_dca(candles, start_idx, side, entry_bid, atr_m15, spread_usd, 
                               target_r=1.5, max_bars=60):
    entry_1 = entry_bid + spread_usd if side == 'BUY' else entry_bid
    step = 1.2 * atr_m15
    seed_sl_dist = 1.5 * atr_m15
    tp_dist_seed = target_r * 1.4 * atr_m15

    # Orders active: list of dict {'tier': int, 'entry': float, 'vol': float}
    orders = [{'tier': 1, 'entry': entry_1, 'vol': 1.0}]
    realized_scrapped_pnl = 0.0
    end_idx = min(len(candles), start_idx + max_bars)

    for idx in range(start_idx, end_idx):
        c = candles[idx]
        duration = idx - start_idx + 1

        # 1. Check Take Profit for remaining active orders + scrapped PnL
        tot_vol = sum(o['vol'] for o in orders)
        if len(orders) == 1 and orders[0]['tier'] == 1:
            # Seed only
            if side == 'BUY' and c.high >= entry_1 + tp_dist_seed:
                return True, round(tp_dist_seed / (1.4 * atr_m15) - 0.05, 3), duration, orders
            elif side == 'SELL' and c.low + spread_usd <= entry_1 - tp_dist_seed:
                return True, round(tp_dist_seed / (1.4 * atr_m15) - 0.05, 3), duration, orders
        else:
            # Multi-tier or post-scrapping: target BE of remaining orders + small buffer
            be_price = sum(o['entry'] * o['vol'] for o in orders) / tot_vol
            basket_tp = be_price + (0.40 * atr_m15) if side == 'BUY' else be_price - (0.40 * atr_m15)
            if (side == 'BUY' and c.high >= basket_tp) or (side == 'SELL' and c.low + spread_usd <= basket_tp):
                exit_price = basket_tp
                active_pnl = sum(o['vol'] * (exit_price - o['entry']) for o in orders) if side == 'BUY' else sum(o['vol'] * (o['entry'] - (exit_price + spread_usd)) for o in orders)
                total_net_pnl = active_pnl + realized_scrapped_pnl
                net_r = total_net_pnl / (1.4 * atr_m15) - 0.08
                return net_r > 0, round(net_r, 3), duration, orders

        # 2. Check Scrapping & Tier Adds
        if len(orders) == 1 and orders[0]['tier'] == 1:
            # Check Add Tier 2
            if side == 'BUY' and c.low <= entry_1 - step:
                orders.append({'tier': 2, 'entry': entry_1 - step, 'vol': 1.0})
            elif side == 'SELL' and c.high + spread_usd >= entry_1 + step:
                orders.append({'tier': 2, 'entry': entry_1 + step, 'vol': 1.0})

        elif any(o['tier'] == 1 for o in orders) and len(orders) == 2:
            # Check Scrapping Tier 1 when adverse reaches 1.8*step (2.16 ATR)
            if side == 'BUY' and c.low <= entry_1 - (1.8 * step):
                # SCRAP TIER 1: Close Tier 1 at loss of 1.8*step (~1.5R)
                t1 = [o for o in orders if o['tier'] == 1][0]
                exit_t1 = entry_1 - (1.8 * step)
                realized_scrapped_pnl += t1['vol'] * (exit_t1 - t1['entry'])
                orders = [o for o in orders if o['tier'] != 1]
                # AUD-05 fix: Only fill Tier 3 if reachable quote reaches 2.0*step (2.40 ATR)!
                if c.low <= entry_1 - (2.0 * step):
                    orders.append({'tier': 3, 'entry': entry_1 - (2.0 * step), 'vol': 1.2})
            elif side == 'SELL' and c.high + spread_usd >= entry_1 + (1.8 * step):
                t1 = [o for o in orders if o['tier'] == 1][0]
                exit_t1 = entry_1 + (1.8 * step)
                realized_scrapped_pnl += t1['vol'] * (t1['entry'] - (exit_t1 + spread_usd))
                orders = [o for o in orders if o['tier'] != 1]
                if c.high + spread_usd >= entry_1 + (2.0 * step):
                    orders.append({'tier': 3, 'entry': entry_1 + (2.0 * step), 'vol': 1.2})
        elif not any(o['tier'] == 1 for o in orders) and not any(o['tier'] == 3 for o in orders):
            # Tier 1 was already scrapped on an earlier bar; check if Tier 3 is reached now:
            if side == 'BUY' and c.low <= entry_1 - (2.0 * step):
                orders.append({'tier': 3, 'entry': entry_1 - (2.0 * step), 'vol': 1.2})
            elif side == 'SELL' and c.high + spread_usd >= entry_1 + (2.0 * step):
                orders.append({'tier': 3, 'entry': entry_1 + (2.0 * step), 'vol': 1.2})

        # 3. Emergency Stop Loss on remaining active orders (at 3.0x ATR from entry_1)
        emergency_dist = 2.8 * atr_m15
        if side == 'BUY':
            if entry_1 - c.low >= emergency_dist:
                exit_price = entry_1 - emergency_dist
                active_pnl = sum(o['vol'] * (exit_price - o['entry']) for o in orders)
                total_net_pnl = active_pnl + realized_scrapped_pnl
                return False, round(total_net_pnl / (1.4 * atr_m15) - 0.10, 3), duration, orders
        else:
            if (c.high + spread_usd) - entry_1 >= emergency_dist:
                exit_price = entry_1 + emergency_dist
                active_pnl = sum(o['vol'] * (o['entry'] - exit_price) for o in orders)
                total_net_pnl = active_pnl + realized_scrapped_pnl
                return False, round(total_net_pnl / (1.4 * atr_m15) - 0.10, 3), duration, orders

    last_c = candles[end_idx - 1]
    active_pnl = sum(o['vol'] * (last_c.close - o['entry']) for o in orders) if side == 'BUY' else sum(o['vol'] * (o['entry'] - (last_c.close + spread_usd)) for o in orders)
    tot_pnl = active_pnl + realized_scrapped_pnl
    net_r = tot_pnl / (1.4 * atr_m15) - 0.10
    return net_r > 0, round(net_r, 3), end_idx - start_idx, orders

samples_def = [
    ('Sample_3', -600, -400),
    ('Sample_2', -400, -200),
    ('Sample_1', -200, 0),
]
candidates_data = []
for key, s_idx, e_idx in samples_def:
    xau_c, target_dates = load_candles_slice(PARQUET_DIR / 'XAUUSDm_M15.parquet', s_idx, e_idx)
    btc_c, _ = load_candles_slice(PARQUET_DIR / 'BTCUSDm_M15.parquet', s_idx, e_idx)
    candidates_data.append((xau_c, btc_c, target_dates))

all_trades_r = []
for xau_c, btc_c, target_dates in candidates_data:
    for symbol, candles, spread_pips, pt_val, th in [('XAUUSDm', xau_c, 2.0, 0.1, 0.48), ('BTCUSDm', btc_c, 10.0, 1.0, 0.50)]:
        spread_usd = spread_pips * pt_val
        last_exit = -1
        for i in range(SCORING_MIN_BARS - 1, len(candles) - 60):
            if i < last_exit: continue
            cur = candles[i]
            dt = cur.time_utc
            if not (7 <= dt.hour < 20): continue
            bars = candles[i - SCORING_MIN_BARS + 1 : i + 1]
            a = atr(bars, 14)
            if a <= 0 or is_in_red_news_blackout(cur, a): continue

            rb = evaluate_scoring_matrix(bars, 'BUY', cur.close, a, threshold=th)
            rs = evaluate_scoring_matrix(bars, 'SELL', cur.close, a, threshold=th)
            side = 'BUY' if rb.action == 'CONFIRMED_BUY' else ('SELL' if rs.action == 'CONFIRMED_SELL' else None)
            if not side: continue

            win, pnl_r, dur, _ = sim_rollover_scrapping_dca(candles, i + 1, side, cur.close, a, spread_usd, target_r=1.5)
            last_exit = i + dur + 1
            all_trades_r.append(pnl_r)

wins = [r for r in all_trades_r if r > 0]
losses = [abs(r) for r in all_trades_r if r < 0]
aw = float(np.mean(wins)) if wins else 0.0
al = float(np.mean(losses)) if losses else 0.0
payoff = aw / al if al else 0.0
ratio_needed = 1.0 / payoff if payoff else 0.0
wr = len(wins) / len(all_trades_r) * 100.0
exp = np.mean(all_trades_r)
tot_r = sum(all_trades_r)

cum = np.cumsum(all_trades_r)
peak = np.maximum.accumulate(cum)
dd_r = float(np.max(peak - cum))

print("=== KẾT QUẢ ĐỘT PHÁ CỦA CƠ CHẾ ROLLOVER SCRAPPING DCA ===")
print(f"Tổng số rổ: {len(all_trades_r)}")
print(f"Win Rate: {wr:.1f}%")
print(f"Mức ăn bình quân / rổ thắng: +{aw:.2f}R")
print(f"Mức thua bình quân / rổ thua: -{al:.2f}R")
print(f"PAYOFF RATIO: {payoff:.3f} (Chỉ cần {ratio_needed:.2f} lệnh thắng bù 1 lệnh thua!)")
print(f"KỲ VỌNG TOÁN HỌC E(R): {exp:+.3f}R / rổ (Tổng Net R = {tot_r:+.1f}R | MaxDD = {dd_r:.1f}R)")
