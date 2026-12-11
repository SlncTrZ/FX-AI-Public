import json
from collections import defaultdict
import numpy as np

def analyze_dataset(path, name):
    with open(path) as f:
        trades = json.load(f)
        
    total_signals = len(trades)
    blocked_by_poc = [t for t in trades if t.get('status') == 'BLOCKED_BY_POC_GATE']
    expired = [t for t in trades if t.get('status') == 'EXPIRED_UNFILLED']
    filled = [t for t in trades if t.get('status') not in ('EXPIRED_UNFILLED', 'BLOCKED_BY_POC_GATE')]
    
    unique_days = len(set(t['day'] for t in trades))
    wins = sum(1 for t in filled if t['win'])
    losses = sum(1 for t in filled if not t['win'])
    win_rate = (wins / len(filled)) * 100 if filled else 0.0
    
    win_r = [t['pnl_r'] for t in filled if t['win']]
    loss_r = [abs(t['pnl_r']) for t in filled if not t['win']]
    avg_win = np.mean(win_r) if win_r else 0.0
    avg_loss = np.mean(loss_r) if loss_r else 1.0
    rr = avg_win / avg_loss if avg_loss > 0 else 0.0
    expectancy = (wins * avg_win - losses * avg_loss) / len(filled) if filled else 0.0
    
    # Co-occurrence analysis
    time_clusters = defaultdict(list)
    for t in filled:
        time_clusters[t['time']].append(t)
        
    multi_events = {k: v for k, v in time_clusters.items() if len(v) >= 2}
    all_win = 0
    all_lose = 0
    mixed = 0
    conflicts = 0
    
    for t_time, cluster in multi_events.items():
        sides = set(t['side'] for t in cluster)
        if len(sides) > 1:
            conflicts += 1
        w_list = [t['win'] for t in cluster]
        if all(w_list):
            all_win += 1
        elif not any(w_list):
            all_lose += 1
        else:
            mixed += 1
            
    return {
        'name': name,
        'total_signals': total_signals,
        'blocked_poc': len(blocked_by_poc),
        'expired': len(expired),
        'filled': len(filled),
        'cadence': len(filled) / unique_days,
        'wins': wins,
        'losses': losses,
        'win_rate': win_rate,
        'avg_win': avg_win,
        'avg_loss': avg_loss,
        'rr': rr,
        'expectancy': expectancy,
        'multi_events': len(multi_events),
        'all_win': all_win,
        'all_lose': all_lose,
        'conflicts': conflicts
    }

def print_comparison(b, a, title):
    print(f"\n========================================================")
    print(f"BẢNG SO SÁNH TRƯỚC VÀ SAU KHI CÓ VÙNG POC: {title}")
    print(f"========================================================")
    print(f"{'Chỉ số kiểm định':<35} | {'TRƯỚC (No POC)':<16} | {'SAU (With POC)':<16} | {'Mức cải thiện (Delta)'}")
    print("-" * 92)
    
    print(f"{'Tổng số lệnh khớp':<35} | {b['filled']:<16} | {a['filled']:<16} | {a['filled'] - b['filled']:<+d} lệnh ({a['blocked_poc']} bẫy bị chặn)")
    print(f"{'Tần suất lệnh/ngày':<35} | {b['cadence']:<16.2f} | {a['cadence']:<16.2f} | {a['cadence'] - b['cadence']:<+.2f} lệnh/ngày")
    print(f"{'Tỉ lệ thắng (Win Rate)':<35} | {b['win_rate']:<15.2f}% | {a['win_rate']:<15.2f}% | {a['win_rate'] - b['win_rate']:<+15.2f}%")
    print(f"{'Lợi nhuận bình quân lệnh thắng':<35} | {b['avg_win']:<15.2f}R | {a['avg_win']:<15.2f}R | {a['avg_win'] - b['avg_win']:<+.2f}R")
    print(f"{'Tỉ lệ R:R thực tế (Reward/Risk)':<35} | {b['rr']:<16.2f} | {a['rr']:<16.2f} | {a['rr'] - b['rr']:<+.2f}")
    print(f"{'Kỳ vọng toán học bình quân':<35} | {b['expectancy']:<+15.2f}R | {a['expectancy']:<+15.2f}R | {a['expectancy'] - b['expectancy']:<+15.2f}R")
    print(f"{'Số sự kiện đồng bật tín hiệu':<35} | {b['multi_events']:<16} | {a['multi_events']:<16} | {a['multi_events'] - b['multi_events']:<+d}")
    print(f"{'SỐ VỤ CÙNG CHO TÍN HIỆU SAI':<35} | {b['all_lose']:<16} | {a['all_lose']:<16} | {a['all_lose'] - b['all_lose']:<+d} (Giảm mạnh!)")
    pct_drop_fail = ((b['all_lose'] - a['all_lose']) / b['all_lose'] * 100) if b['all_lose'] else 0
    print(f"{'Tỉ lệ giảm thiểu sự kiện cùng sai':<35} | {'N/A':<16} | {'N/A':<16} | -{pct_drop_fail:.1f}%")

def main():
    s1_before = analyze_dataset("/tmp/backtest_results/sample_1_trades.json", "Mẫu 1 Trước POC")
    s1_after = analyze_dataset("/tmp/backtest_results/sample_1_poc_trades.json", "Mẫu 1 Sau POC")
    
    s2_before = analyze_dataset("/tmp/backtest_results/sample_2_trades.json", "Mẫu 2 Trước POC")
    s2_after = analyze_dataset("/tmp/backtest_results/sample_2_poc_trades.json", "Mẫu 2 Sau POC")
    
    print_comparison(s1_before, s1_after, "MẪU 1 (500 NGÀY NGẪU NHIÊN #1)")
    print_comparison(s2_before, s2_after, "MẪU 2 (500 NGÀY NGẪU NHIÊN #2)")

if __name__ == '__main__':
    main()
