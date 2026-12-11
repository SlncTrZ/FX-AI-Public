import json
from pathlib import Path
from collections import defaultdict
import numpy as np

def analyze_sample(trades_path, label):
    with open(trades_path) as f:
        trades = json.load(f)
        
    print(f"\n========================================================")
    print(f"BÁO CÁO PHÂN TÍCH: {label}")
    print(f"Tổng số tín hiệu ghi nhận: {len(trades)}")
    print(f"========================================================")
    
    # Lọc các lệnh thực sự khớp (loại bỏ EXPIRED_UNFILLED)
    filled = [t for t in trades if t['status'] != 'EXPIRED_UNFILLED']
    expired = [t for t in trades if t['status'] == 'EXPIRED_UNFILLED']
    
    unique_days = len(set(t['day'] for t in trades))
    print(f"Số ngày giao dịch thực nghiệm: {unique_days} ngày")
    print(f"Tổng số lệnh thực sự khớp (Filled): {len(filled)} lệnh ({len(filled)/unique_days:.2f} lệnh/ngày/danh mục)")
    print(f"Số lệnh Limit hết hạn không khớp (Expired Unfilled): {len(expired)} lệnh")
    
    # 1. Phân tích chi tiết theo từng chiến lược
    strat_stats = defaultdict(lambda: {
        'signals': 0, 'filled': 0, 'wins': 0, 'losses': 0, 'time_exits': 0,
        'win_r': [], 'loss_r': [], 'all_r': [], 'daily_counts': defaultdict(int)
    })
    
    for t in trades:
        sid = t['sid']
        day = t['day']
        s = strat_stats[sid]
        s['signals'] += 1
        
        if t['status'] != 'EXPIRED_UNFILLED':
            s['filled'] += 1
            s['daily_counts'][day] += 1
            s['all_r'].append(t['pnl_r'])
            if t['win']:
                s['wins'] += 1
                s['win_r'].append(t['pnl_r'])
            else:
                s['losses'] += 1
                s['loss_r'].append(abs(t['pnl_r']))
            if t['status'] == 'TIME_EXIT':
                s['time_exits'] += 1
                
    print("\n--- CHI TIẾT TỪNG CHIẾN LƯỢC ĐƠN LẺ ---")
    print(f"{'Chiến lược':<26} | {'Khớp/ngày':<9} | {'Tổng lệnh':<9} | {'Thắng':<6} | {'Thua':<6} | {'WinRate':<8} | {'Avg Win R':<9} | {'Expectancy':<10}")
    print("-" * 105)
    
    for sid in sorted(strat_stats.keys()):
        s = strat_stats[sid]
        filled_cnt = s['filled']
        if filled_cnt == 0:
            print(f"{sid:<26} | 0.00      | 0         | 0      | 0      | 0.0%     | N/A       | N/A")
            continue
            
        cadence = filled_cnt / unique_days
        win_rate = (s['wins'] / filled_cnt) * 100
        avg_win_r = np.mean(s['win_r']) if s['win_r'] else 0.0
        avg_loss_r = np.mean(s['loss_r']) if s['loss_r'] else 1.0
        # Expectancy E = (WR * AvgWinR) - (LR * AvgLossR)
        expectancy = (s['wins'] * avg_win_r - s['losses'] * avg_loss_r) / filled_cnt
        
        print(f"{sid:<26} | {cadence:<9.2f} | {filled_cnt:<9} | {s['wins']:<6} | {s['losses']:<6} | {win_rate:<7.1f}% | {avg_win_r:<9.2f}R | {expectancy:<+9.2f}R")
        
    # 2. Tổng kết toàn danh mục
    total_wins = sum(1 for t in filled if t['win'])
    total_losses = sum(1 for t in filled if not t['win'])
    total_win_rate = (total_wins / len(filled)) * 100 if filled else 0
    all_win_r = [t['pnl_r'] for t in filled if t['win']]
    all_loss_r = [abs(t['pnl_r']) for t in filled if not t['win']]
    avg_win_r = np.mean(all_win_r) if all_win_r else 0
    avg_loss_r = np.mean(all_loss_r) if all_loss_r else 1.0
    realized_rr = avg_win_r / avg_loss_r if avg_loss_r > 0 else 0
    overall_expectancy = (total_wins * avg_win_r - total_losses * avg_loss_r) / len(filled)
    
    print("\n--- TỔNG KẾT DANH MỤC TRÊN 500 NGÀY ---")
    print(f"Tổng số lệnh thắng: {total_wins}")
    print(f"Tổng số lệnh thua: {total_losses}")
    print(f"Tỉ lệ thắng (Win Rate): {total_win_rate:.2f}%")
    print(f"Tỉ lệ R:R bình quân (Reward/Risk): {realized_rr:.2f} : 1  (Avg Win: +{avg_win_r:.2f}R, Avg Loss: -{avg_loss_r:.2f}R)")
    print(f"Kỳ vọng toán học bình quân mỗi lệnh: {overall_expectancy:+.2f}R")
    
    # 3. Phân tích Hiện tượng Nhiều Chiến Lược Cùng Tín hiệu (Co-occurrence / False Signal Correlation)
    # Gom nhóm theo thời điểm phát tín hiệu (time)
    time_clusters = defaultdict(list)
    for t in filled:
        time_clusters[t['time']].append(t)
        
    multi_signal_events = {k: v for k, v in time_clusters.items() if len(v) >= 2}
    print(f"\n--- PHÂN TÍCH HIỆN TƯỢNG ĐỒNG BẬT TÍN HIỆU (CO-OCCURRENCE) ---")
    print(f"Số thời điểm có từ 2 chiến lược cùng khớp lệnh: {len(multi_signal_events)}")
    
    all_win_events = 0
    all_loss_events = 0
    mixed_events = 0
    conflicting_direction_events = 0
    
    severe_failure_clusters = []
    
    for t_time, cluster in multi_signal_events.items():
        sides = set(t['side'] for t in cluster)
        if len(sides) > 1:
            conflicting_direction_events += 1
            
        wins = [t['win'] for t in cluster]
        if all(wins):
            all_win_events += 1
        elif not any(wins):
            all_loss_events += 1
            severe_failure_clusters.append((t_time, len(cluster), [t['sid'] for t in cluster], cluster[0]['side']))
        else:
            mixed_events += 1
            
    print(f"1. Số sự kiện CÙNG THẮNG (Tất cả chiến lược đồng thuận và ĐÚNG): {all_win_events} ({all_win_events/len(multi_signal_events)*100:.1f}%)")
    print(f"2. Số sự kiện CÙNG CHO TÍN HIỆU SAI (Tất cả chiến lược đồng thuận nhưng ĐỀU THUA): {all_loss_events} ({all_loss_events/len(multi_signal_events)*100:.1f}%)")
    print(f"3. Số sự kiện Kết quả Hỗn hợp (Chiến lược thắng, chiến lược hòa/thua): {mixed_events} ({mixed_events/len(multi_signal_events)*100:.1f}%)")
    print(f"4. Số sự kiện XUNG ĐỘT HƯỚNG (Vừa có BUY vừa có SELL tại cùng 1 nến): {conflicting_direction_events} ({conflicting_direction_events/len(multi_signal_events)*100:.1f}%)")
    
    print("\n--- MẪU 3 SỰ KIỆN CÙNG CHO TÍN HIỆU SAI NGHIÊM TRỌNG NHẤT (Whipsaw False Breakout) ---")
    severe_failure_clusters.sort(key=lambda x: x[1], reverse=True)
    for ev in severe_failure_clusters[:5]:
        print(f"  Thời điểm: {ev[0]} | Hướng: {ev[3]} | Số chiến lược cùng thua: {ev[1]} | Danh sách: {ev[2]}")
        
    return {
        'total_filled': len(filled),
        'cadence': len(filled)/unique_days,
        'win_rate': total_win_rate,
        'avg_win_r': avg_win_r,
        'avg_loss_r': avg_loss_r,
        'realized_rr': realized_rr,
        'expectancy': overall_expectancy,
        'multi_events': len(multi_signal_events),
        'all_win_events': all_win_events,
        'all_loss_events': all_loss_events,
        'conflicting_events': conflicting_direction_events,
        'strat_stats': {k: {'filled': v['filled'], 'wins': v['wins'], 'losses': v['losses'], 'cadence': v['filled']/unique_days, 'win_rate': v['wins']/v['filled']*100 if v['filled'] else 0} for k, v in strat_stats.items()}
    }

def main():
    r1 = analyze_sample("/tmp/backtest_results/sample_1_trades.json", "MẪU 1 (500 NGÀY NGẪU NHIÊN #1)")
    r2 = analyze_sample("/tmp/backtest_results/sample_2_trades.json", "MẪU 2 (500 NGÀY NGẪU NHIÊN #2)")
    
    print("\n========================================================")
    print("SO SÁNH ĐỐI CHIẾU TÍNH ỔN ĐỊNH: MẪU 1 vs MẪU 2 (1000 NGÀY)")
    print("========================================================")
    print(f"{'Chỉ số kiểm định':<32} | {'Mẫu 1 (500 ngày)':<18} | {'Mẫu 2 (500 ngày)':<18} | {'Độ lệch (Variance)'}")
    print("-" * 85)
    print(f"{'Tổng số lệnh khớp':<32} | {r1['total_filled']:<18} | {r2['total_filled']:<18} | {abs(r1['total_filled'] - r2['total_filled'])}")
    print(f"{'Tần suất lệnh/ngày':<32} | {r1['cadence']:<18.2f} | {r2['cadence']:<18.2f} | {abs(r1['cadence'] - r2['cadence']):.2f}")
    print(f"{'Tỉ lệ thắng (Win Rate)':<32} | {r1['win_rate']:<17.2f}% | {r2['win_rate']:<17.2f}% | {abs(r1['win_rate'] - r2['win_rate']):.2f}%")
    print(f"{'Tỉ lệ R:R thực tế':<32} | {r1['realized_rr']:<18.2f} | {r2['realized_rr']:<18.2f} | {abs(r1['realized_rr'] - r2['realized_rr']):.2f}")
    print(f"{'Kỳ vọng bình quân mỗi lệnh':<32} | {r1['expectancy']:<+17.2f}R | {r2['expectancy']:<+17.2f}R | {abs(r1['expectancy'] - r2['expectancy']):.2f}R")
    print(f"{'Sự kiện cùng sai (All-Lose)':<32} | {r1['all_loss_events']:<18} | {r2['all_loss_events']:<18} | {abs(r1['all_loss_events'] - r2['all_loss_events'])}")

if __name__ == '__main__':
    main()
