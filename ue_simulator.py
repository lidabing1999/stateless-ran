"""
UE Simulator (用户终端模拟器)
==============================
模拟手机的协议栈和上层应用，负责：
1. 阶段 1 — 信令：向 CP 发送 PDU Session Establishment Request (HTTP)
2. 阶段 2 — 数据面：通过 UDP Socket 向 UP Service 高速发包
3. 阶段 3 — 统计：监测发包速率、卡顿期、丢包率

UE 始终通过 K8s Service IP 发包，不感知 UP Pod 的生死。
"""

import os
import sys
import csv
import json
import time
import socket
import struct
import threading
import requests

# --- 配置 ---
UE_ID = os.environ.get("UE_ID", "UE_10086")
CP_URL = os.environ.get("CP_URL", "http://cp-service:8080")
PACKET_RATE = int(os.environ.get("PACKET_RATE", 1000))       # 目标发包速率 pkt/s
PAYLOAD_SIZE = int(os.environ.get("PAYLOAD_SIZE", 64))        # 模拟载荷大小 bytes
STATS_INTERVAL = int(os.environ.get("STATS_INTERVAL", 1000))  # 每 N 包打印一次统计
ACK_LISTEN = os.environ.get("ACK_LISTEN", "true").lower() == "true"
METRICS_FILE = os.environ.get("METRICS_FILE", "/tmp/ue_metrics.csv")

# --- 全局状态 ---
session_info = None
_experiment_start = time.time()   # 全局实验起始时间（用于 CSV 时间轴）


def establish_session():
    """阶段 1：向 CP 发起 PDU Session 建立请求"""
    url = f"{CP_URL}/pdu-session/establish"
    payload = {"ue_id": UE_ID}

    print(f"[UE] Sending PDU Session Establishment Request to CP...")
    print(f"[UE] CP URL: {url}")

    max_retries = 30
    for attempt in range(1, max_retries + 1):
        try:
            resp = requests.post(url, json=payload, timeout=5)
            if resp.status_code == 200:
                data = resp.json()
                print(f"[UE] === PDU Session Established ===")
                print(f"[UE]   UE_ID:     {data['ue_id']}")
                print(f"[UE]   TEID:      {data['teid']}")
                print(f"[UE]   QoS:       {data['qos_profile']}")
                print(f"[UE]   UP Entry:  {data['up_service_host']}:{data['up_service_port']}")
                return data
            else:
                print(f"[UE] CP returned {resp.status_code}: {resp.text}")
        except requests.exceptions.ConnectionError:
            print(f"[UE] CP not ready, retry {attempt}/{max_retries}...")
        except Exception as e:
            print(f"[UE] Error: {e}, retry {attempt}/{max_retries}...")
        time.sleep(2)

    print("[UE] FATAL: Cannot reach CP after retries. Exiting.")
    sys.exit(1)


def data_plane_loop(up_host, up_port):
    """阶段 2：高速 UDP 数据发送 + ACK 接收（双线程）"""

    # 解析 UP Service 地址
    print(f"[UE] Resolving UP Service: {up_host}:{up_port}")
    try:
        up_ip = socket.gethostbyname(up_host)
        print(f"[UE] UP Service resolved to: {up_ip}")
    except socket.gaierror:
        print(f"[UE] WARNING: Cannot resolve {up_host}, using as-is")
        up_ip = up_host

    dest = (up_ip, up_port)

    # 创建 socket 并绑定固定本地端口，发包和收ACK共用同一fd
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("0.0.0.0", 0))  # 绑定到随机端口，保证源端口固定
    local_port = sock.getsockname()[1]
    print(f"[UE] Local UDP port: {local_port}")

    dummy_payload = b'\xAA' * PAYLOAD_SIZE
    sleep_interval = 1.0 / PACKET_RATE

    # 共享统计变量（用 list 包装以便线程间修改）
    total_acks = [0]
    last_ack_sn = [-1]
    gap_start = [None]
    max_gap_ms = [0.0]
    ack_lock = threading.Lock()

    print(f"[UE] === Data Plane Started ===")
    print(f"[UE]   Target Rate:  {PACKET_RATE} pkt/s")
    print(f"[UE]   Payload Size: {PAYLOAD_SIZE} bytes")
    print(f"[UE]   Destination:  {dest}")

    # --- ACK 接收线程（blocking，独立于发包循环）---
    def ack_receiver():
        sock.settimeout(2.0)
        while True:
            try:
                ack_data, _ = sock.recvfrom(256)
                if len(ack_data) >= 4:
                    ack_sn = struct.unpack("!I", ack_data[:4])[0]
                    with ack_lock:
                        total_acks[0] += 1
                        if gap_start[0] is not None:
                            gap_ms = (time.time() - gap_start[0]) * 1000
                            max_gap_ms[0] = max(max_gap_ms[0], gap_ms)
                            print(f"[UE] *** RECOVERY DETECTED *** "
                                  f"Gap: {gap_ms:.1f}ms, ACK SN: {ack_sn}")
                            gap_start[0] = None
                        last_ack_sn[0] = ack_sn
            except socket.timeout:
                # 超时说明 UP 可能宕机中，标记 gap 起始
                with ack_lock:
                    if total_acks[0] > 0 and gap_start[0] is None:
                        gap_start[0] = time.time()
            except Exception:
                pass

    if ACK_LISTEN:
        t = threading.Thread(target=ack_receiver, daemon=True)
        t.start()

    # --- CSV 指标写入线程（每秒一行）---
    csv_f = open(METRICS_FILE, 'w', newline='', buffering=1)
    csv_writer = csv.writer(csv_f)
    csv_writer.writerow([
        'elapsed_s', 'total_sent', 'total_acked',
        'send_rate_pps', 'ack_rate_pps', 'loss_pct',
        'gap_active', 'current_gap_ms', 'max_gap_ms', 'last_ack_sn'
    ])

    prev_sent = [0]
    prev_acks = [0]

    def metrics_writer():
        while True:
            time.sleep(1.0)
            now = time.time()
            elapsed = now - _experiment_start
            with ack_lock:
                sent = total_sent          # 主线程变量，粗略读取即可
                acks = total_acks[0]
                gap_active = 1 if gap_start[0] is not None else 0
                cur_gap = (now - gap_start[0]) * 1000 if gap_start[0] else 0.0
                mgap = max_gap_ms[0]
                lsn = last_ack_sn[0]
            s_rate = sent - prev_sent[0]
            a_rate = acks - prev_acks[0]
            # 增量 loss：本窗口内的实时丢包率
            loss = (1 - a_rate / s_rate) * 100 if s_rate > 0 else 0.0
            loss = max(0.0, min(100.0, loss))
            csv_writer.writerow([
                f"{elapsed:.3f}", sent, acks,
                s_rate, a_rate, f"{loss:.2f}",
                gap_active, f"{cur_gap:.1f}", f"{mgap:.1f}", lsn
            ])
            prev_sent[0] = sent
            prev_acks[0] = acks

    tm = threading.Thread(target=metrics_writer, daemon=True)
    tm.start()
    print(f"[UE] Metrics CSV: {METRICS_FILE}")

    # --- 发包主循环 ---
    sn = 0
    total_sent = 0
    period_start = time.time()
    period_sent = 0
    prev_acks = 0       # 上个周期结束时的累计 ACK 数（用于增量 loss 计算）
    ue_id_bytes = UE_ID.encode()

    while True:
        frame = struct.pack(f"!B{len(ue_id_bytes)}sI",
                            len(ue_id_bytes), ue_id_bytes, sn) + dummy_payload
        try:
            sock.sendto(frame, dest)
            total_sent += 1
            period_sent += 1
            sn += 1
        except Exception:
            pass  # 网络不可达时静默丢弃，模拟无线环境恶化

        # --- 周期性统计 ---
        if total_sent % STATS_INTERVAL == 0:
            now = time.time()
            elapsed = now - period_start
            rate = period_sent / elapsed if elapsed > 0 else 0
            with ack_lock:
                acks = total_acks[0]
                mgap = max_gap_ms[0]
                gap_active = gap_start[0] is not None
            # 增量 loss：本周期新发 vs 本周期新 ACK，UP 停止后立刻显示 100%
            delta_sent = STATS_INTERVAL
            delta_acks = acks - prev_acks
            loss_rate = (1 - delta_acks / delta_sent) * 100 if delta_sent > 0 else 0.0
            loss_rate = max(0.0, min(100.0, loss_rate))
            gap_str = f", GAP_ACTIVE" if gap_active else ""
            gap_info = f", MaxGap: {mgap:.1f}ms" if mgap > 0 else ""
            print(f"[UE] Sent: {total_sent:>8d} | SN: {sn:>6d} | "
                  f"Rate: {rate:>7.0f} pkt/s | ACKs: {acks}, Loss: {loss_rate:.1f}%{gap_info}{gap_str}")
            period_start = now
            period_sent = 0
            prev_acks = acks

        time.sleep(sleep_interval)


if __name__ == "__main__":
    print(f"[UE] === User Equipment Simulator ===")
    print(f"[UE] UE_ID: {UE_ID}")

    # 阶段 1：PDU Session 建立
    session_info = establish_session()

    up_host = session_info["up_service_host"]
    up_port = session_info["up_service_port"]

    # 阶段 2：高速数据面
    print(f"[UE] Entering data plane mode...")
    time.sleep(1)  # 给 UP 一点启动时间
    data_plane_loop(up_host, up_port)
