#!/usr/bin/env python3
"""
plot.py — 实验数据可视化
=========================
从 CSV 指标文件生成论文用实验图。

用法：
  python plot.py --ue-csv ue_metrics.csv --up-csv up_metrics.csv
  python plot.py --compare stateless_up.csv stateful_up.csv --ue-csv ue_metrics.csv
  python plot.py --all-dir ./collected/   # 自动识别目录下所有 CSV

生成图表：
  Fig1: 吞吐量时序图（含宕机事件标注）
  Fig2: 端到端延迟时序图
  Fig3: 无状态 vs 有状态 恢复时间对比（柱状图）
  Fig4: CP 信令开销对比（柱状图）
  Fig5: UE 侧数据流连续性（发包率 + ACK率 + Loss率）
"""

import os
import sys
import csv
import argparse
import matplotlib
matplotlib.use('Agg')  # 无显示器环境
import matplotlib.pyplot as plt
import matplotlib.patches as mpatches
import numpy as np

# 图表样式
plt.rcParams.update({
    'font.size': 12,
    'axes.titlesize': 14,
    'axes.labelsize': 12,
    'lines.linewidth': 2,
    'grid.alpha': 0.3,
    'figure.dpi': 150,
})

COLORS = {
    'stateless': '#2196F3',   # 蓝色
    'stateful':  '#F44336',   # 红色
    'ue_send':   '#4CAF50',   # 绿色
    'ue_ack':    '#FF9800',   # 橙色
    'crash':     '#9C27B0',   # 紫色（宕机事件）
}


def read_csv(filepath):
    """读取 CSV 文件，返回 {列名: [值列表]} 字典"""
    if not os.path.exists(filepath):
        print(f"[Plot] WARNING: {filepath} not found")
        return {}
    rows = []
    with open(filepath, newline='') as f:
        reader = csv.DictReader(f)
        for row in reader:
            rows.append(row)
    if not rows:
        return {}
    result = {k: [] for k in rows[0]}
    for row in rows:
        for k, v in row.items():
            try:
                result[k].append(float(v))
            except (ValueError, TypeError):
                result[k].append(v)
    return result


def find_crash_time(up_data):
    """从 UP metrics 中推断宕机时刻：吞吐量从正常跌到 0 的时间点"""
    if 'pkt_rate_pps' not in up_data or 'elapsed_s' not in up_data:
        return None
    rates = up_data['pkt_rate_pps']
    times = up_data['elapsed_s']
    # 找到第一个显著下降后又恢复的位置
    for i in range(1, len(rates) - 1):
        if rates[i] < rates[i-1] * 0.3 and rates[i-1] > 100:
            return times[i]
    return None


def find_recovery_time(up_data):
    """找到恢复时刻（last_recovery_ms 首次非零的时间点）"""
    if 'last_recovery_ms' not in up_data:
        return None, None
    for i, v in enumerate(up_data['last_recovery_ms']):
        if v > 0:
            return up_data['elapsed_s'][i], v
    return None, None


# ─────────────────────────────────────────────
# Fig 1: 吞吐量时序图（无状态）
# ─────────────────────────────────────────────
def fig_throughput_timeline(up_data, ue_data, output_dir, crash_time=None):
    fig, axes = plt.subplots(2, 1, figsize=(12, 8), sharex=True)

    # 子图1：UP 侧处理速率
    ax1 = axes[0]
    if up_data and 'elapsed_s' in up_data:
        t = up_data['elapsed_s']
        rate = up_data.get('pkt_rate_pps', [])
        arch = up_data.get('architecture', ['stateless'] * len(t))
        color = COLORS['stateless'] if arch[0] == 'stateless' else COLORS['stateful']
        ax1.plot(t, rate, color=color, label='UP Processing Rate')
        ax1.fill_between(t, rate, alpha=0.15, color=color)
    ax1.set_ylabel('Packets/s')
    ax1.set_title('UP Data Plane Throughput (Stateless Architecture)')
    ax1.grid(True)
    ax1.legend(loc='upper right')

    # 子图2：UE 侧发包率 + ACK率
    ax2 = axes[1]
    if ue_data and 'elapsed_s' in ue_data:
        t = ue_data['elapsed_s']
        send_rate = ue_data.get('send_rate_pps', [])
        ack_rate = ue_data.get('ack_rate_pps', [])
        ax2.plot(t, send_rate, color=COLORS['ue_send'], label='UE Send Rate', linestyle='--')
        ax2.plot(t, ack_rate, color=COLORS['ue_ack'], label='UE ACK Rate')
        ax2.fill_between(t, send_rate, ack_rate, alpha=0.2, color='red', label='Lost Window')

    # 标注宕机时刻
    for ax in axes:
        if crash_time:
            ax.axvline(crash_time, color=COLORS['crash'], linestyle=':', linewidth=2, alpha=0.8)
            ax.text(crash_time + 0.1, ax.get_ylim()[1] * 0.9,
                    'UP Crash', color=COLORS['crash'], fontsize=10)

    ax2.set_xlabel('Time (s)')
    ax2.set_ylabel('Packets/s')
    ax2.set_title('UE Send/ACK Rate (Session Continuity Under UP Crash)')
    ax2.grid(True)
    ax2.legend(loc='upper right')

    plt.tight_layout()
    path = os.path.join(output_dir, 'fig1_throughput_timeline.png')
    plt.savefig(path, bbox_inches='tight')
    plt.close()
    print(f"[Plot] Saved: {path}")


# ─────────────────────────────────────────────
# Fig 2: 端到端延迟时序图
# ─────────────────────────────────────────────
def fig_latency_timeline(up_data, output_dir, crash_time=None):
    fig, ax = plt.subplots(figsize=(12, 4))

    if up_data and 'elapsed_s' in up_data:
        t = up_data['elapsed_s']
        lat = up_data.get('avg_latency_us', [])
        arch = up_data.get('architecture', ['stateless'] * len(t))
        color = COLORS['stateless'] if arch[0] == 'stateless' else COLORS['stateful']
        ax.plot(t, lat, color=color, alpha=0.8, label='Avg Processing Latency (µs)')

    if crash_time:
        ax.axvline(crash_time, color=COLORS['crash'], linestyle=':', linewidth=2, alpha=0.8)
        ax.text(crash_time + 0.1, ax.get_ylim()[1] * 0.9,
                'UP Crash', color=COLORS['crash'], fontsize=10)

    ax.set_xlabel('Time (s)')
    ax.set_ylabel('Latency (µs)')
    ax.set_title('UP Processing Latency Timeline')
    ax.grid(True)
    ax.legend()

    plt.tight_layout()
    path = os.path.join(output_dir, 'fig2_latency_timeline.png')
    plt.savefig(path, bbox_inches='tight')
    plt.close()
    print(f"[Plot] Saved: {path}")


# ─────────────────────────────────────────────
# Fig 3: 恢复时间对比（无状态 vs 有状态）
# ─────────────────────────────────────────────
def fig_recovery_comparison(stateless_data, stateful_data, output_dir):
    fig, axes = plt.subplots(1, 2, figsize=(12, 5))

    # 左图：恢复时间柱状图
    ax1 = axes[0]
    labels = ['Stateless UP\n(Read-Through)', 'Stateful UP\n(CP Signaling)']
    colors = [COLORS['stateless'], COLORS['stateful']]

    sl_rec = [v for v in stateless_data.get('last_recovery_ms', []) if v > 0]
    sf_rec = [v for v in stateful_data.get('last_recovery_ms', []) if v > 0]

    sl_mean = np.mean(sl_rec) if sl_rec else 0
    sf_mean = np.mean(sf_rec) if sf_rec else 0
    sl_std = np.std(sl_rec) if sl_rec else 0
    sf_std = np.std(sf_rec) if sf_rec else 0

    bars = ax1.bar(labels, [sl_mean, sf_mean], color=colors, alpha=0.8,
                   yerr=[sl_std, sf_std], capsize=6, width=0.5)
    ax1.set_ylabel('Recovery Time (ms)')
    ax1.set_title('Recovery Time Comparison')
    ax1.grid(True, axis='y')

    # 标注数值
    for bar, val in zip(bars, [sl_mean, sf_mean]):
        ax1.text(bar.get_x() + bar.get_width() / 2, bar.get_height() + 5,
                 f'{val:.0f}ms', ha='center', va='bottom', fontweight='bold')

    # 右图：CP 信令次数
    ax2 = axes[1]
    sl_sig = max(stateless_data.get('recovery_events', [0])) if stateless_data else 0
    sf_sig = max(stateful_data.get('recovery_events', [0])) if stateful_data else 0

    bars2 = ax2.bar(labels, [sl_sig, sf_sig], color=colors, alpha=0.8, width=0.5)
    ax2.set_ylabel('CP Signaling Messages')
    ax2.set_title('CP Signaling Overhead\n(Stateless = Zero Signaling)')
    ax2.grid(True, axis='y')

    for bar, val in zip(bars2, [sl_sig, sf_sig]):
        label = 'ZERO' if val == 0 else str(int(val))
        ax2.text(bar.get_x() + bar.get_width() / 2, bar.get_height() + 0.01,
                 label, ha='center', va='bottom', fontweight='bold',
                 color='green' if val == 0 else 'red')

    plt.tight_layout()
    path = os.path.join(output_dir, 'fig3_recovery_comparison.png')
    plt.savefig(path, bbox_inches='tight')
    plt.close()
    print(f"[Plot] Saved: {path}")


# ─────────────────────────────────────────────
# Fig 4: UE 会话连续性（Loss 率时序）
# ─────────────────────────────────────────────
def fig_session_continuity(ue_data, output_dir):
    fig, axes = plt.subplots(2, 1, figsize=(12, 7), sharex=True)

    if not ue_data or 'elapsed_s' not in ue_data:
        print("[Plot] No UE data for session continuity figure")
        return

    t = ue_data['elapsed_s']

    ax1 = axes[0]
    loss = ue_data.get('loss_pct', [])
    ax1.plot(t, loss, color='red', label='Packet Loss (%)')
    ax1.fill_between(t, loss, alpha=0.2, color='red')
    ax1.set_ylabel('Loss (%)')
    ax1.set_title('Session Continuity: Packet Loss Rate (UE perspective)')
    ax1.set_ylim(-2, max(max(loss) if loss else 10, 10) * 1.1)
    ax1.grid(True)
    ax1.legend()

    ax2 = axes[1]
    gap_active = ue_data.get('gap_active', [])
    gap_ms = ue_data.get('current_gap_ms', [])
    ax2.fill_between(t, gap_ms, alpha=0.5, color=COLORS['crash'], label='ACK Gap Duration (ms)')
    ax2.plot(t, gap_ms, color=COLORS['crash'])
    ax2.set_xlabel('Time (s)')
    ax2.set_ylabel('Gap Duration (ms)')
    ax2.set_title('ACK Gap Duration (indicates UP restart window)')
    ax2.grid(True)
    ax2.legend()

    # 标注 gap 时间段
    for i, (active, g) in enumerate(zip(gap_active, gap_ms)):
        if active and i > 0 and not gap_active[i-1]:
            ax1.axvline(t[i], color=COLORS['crash'], linestyle=':', alpha=0.6)
            ax2.axvline(t[i], color=COLORS['crash'], linestyle=':', alpha=0.6)

    plt.tight_layout()
    path = os.path.join(output_dir, 'fig4_session_continuity.png')
    plt.savefig(path, bbox_inches='tight')
    plt.close()
    print(f"[Plot] Saved: {path}")


# ─────────────────────────────────────────────
# Fig 5: 无状态 vs 有状态 吞吐量叠加对比
# ─────────────────────────────────────────────
def fig_architecture_comparison(stateless_data, stateful_data, output_dir):
    fig, ax = plt.subplots(figsize=(12, 5))

    if stateless_data and 'elapsed_s' in stateless_data:
        t = stateless_data['elapsed_s']
        rate = stateless_data.get('pkt_rate_pps', [])
        ax.plot(t, rate, color=COLORS['stateless'], label='Stateless UP (Read-Through)')

    if stateful_data and 'elapsed_s' in stateful_data:
        t = stateful_data['elapsed_s']
        rate = stateful_data.get('pkt_rate_pps', [])
        ax.plot(t, rate, color=COLORS['stateful'], label=f'Stateful UP (CP Signaling ~{2.0}s delay)')

    ax.set_xlabel('Time (s)')
    ax.set_ylabel('Packets/s')
    ax.set_title('Throughput Comparison: Stateless vs Stateful UP Under Crash Recovery')
    ax.grid(True)
    ax.legend()

    # 添加注释
    ax.annotate('Pod Crash & Recovery Window',
                xy=(0.5, 0.5), xycoords='axes fraction',
                fontsize=9, alpha=0.5, ha='center')

    plt.tight_layout()
    path = os.path.join(output_dir, 'fig5_architecture_comparison.png')
    plt.savefig(path, bbox_inches='tight')
    plt.close()
    print(f"[Plot] Saved: {path}")


def main():
    parser = argparse.ArgumentParser(description='Stateless RAN Experiment Plotter')
    parser.add_argument('--ue-csv', default='ue_metrics.csv', help='UE metrics CSV file')
    parser.add_argument('--up-csv', default='up_metrics.csv', help='UP (stateless) metrics CSV file')
    parser.add_argument('--stateful-csv', default='', help='UP stateful metrics CSV for comparison')
    parser.add_argument('--output-dir', default='./figures', help='Output directory for figures')
    parser.add_argument('--all-dir', default='', help='Directory with all collected CSVs')
    args = parser.parse_args()

    output_dir = args.output_dir
    os.makedirs(output_dir, exist_ok=True)

    # 自动发现模式
    if args.all_dir:
        d = args.all_dir
        ue_path = os.path.join(d, 'ue_metrics.csv')
        up_path = os.path.join(d, 'up_metrics_stateless.csv') or os.path.join(d, 'up_metrics.csv')
        sf_path = os.path.join(d, 'up_metrics_stateful.csv')
    else:
        ue_path = args.ue_csv
        up_path = args.up_csv
        sf_path = args.stateful_csv

    print(f"[Plot] Reading UE metrics: {ue_path}")
    print(f"[Plot] Reading UP metrics: {up_path}")

    ue_data = read_csv(ue_path)
    up_data = read_csv(up_path)
    stateful_data = read_csv(sf_path) if sf_path else {}

    crash_time = find_crash_time(up_data)
    rec_time, rec_ms = find_recovery_time(up_data)
    if crash_time:
        print(f"[Plot] Auto-detected crash at t={crash_time:.1f}s")
    if rec_ms:
        print(f"[Plot] Read-Through recovery: {rec_ms:.1f}ms")

    print(f"[Plot] Generating figures in: {output_dir}")
    print("hello")
    fig_throughput_timeline(up_data, ue_data, output_dir, crash_time)
    fig_latency_timeline(up_data, output_dir, crash_time)
    fig_session_continuity(ue_data, output_dir)

    if stateful_data:
        fig_recovery_comparison(up_data, stateful_data, output_dir)
        fig_architecture_comparison(up_data, stateful_data, output_dir)
        print("[Plot] Comparison figures generated (stateless vs stateful)")
    else:
        print("[Plot] No stateful CSV provided, skipping comparison figures")
        print("[Plot] To generate comparison: --stateful-csv up_metrics_stateful.csv")

    print(f"[Plot] Done! All figures saved to: {output_dir}/")


if __name__ == '__main__':
    main()
