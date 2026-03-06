"""
UP Simulator — Stateful (有状态对比版)
==========================================
传统有状态架构对比实验。

核心差异（与无状态版对比）：
- 状态仅存储在进程内存中，不使用 Redis
- Pod 重启后内存清空，所有 UE 上下文丢失
- 收到未知 UE 的包时，必须向 CP 发起重建信令（模拟信令风暴）
- 重建期间该 UE 的所有包被丢弃（服务中断）
- STATEFUL_RECOVERY_DELAY: 模拟 CP 信令往返 + 重建处理时间

实验结论对比：
  无状态 UP: Recovery ~几十ms（Read-Through），CP 无感知
  有状态 UP: Recovery ~STATEFUL_RECOVERY_DELAY（信令风暴），CP 主动参与
"""

import os
import csv
import time
import struct
import socket
import threading
import requests

# --- 配置 ---
UDP_PORT = int(os.environ.get("UDP_PORT", 9090))
CP_SERVICE_URL = os.environ.get("CP_SERVICE_URL", "http://cp-service:8080")
METRICS_FILE = os.environ.get("METRICS_FILE", "/tmp/up_metrics.csv")
# 模拟 CP 信令往返延迟（秒）。这里是多个网络跳转和处理的额外开销。
STATEFUL_RECOVERY_DELAY = float(os.environ.get("STATEFUL_RECOVERY_DELAY", "2.0"))

PDCP_SN_MAX = 4095

# --- 进程内存状态（Pod 重启后全部丢失！）---
context_store = {}           # {ue_id: {teid, sec_key, qos_profile, pdcp_sn, hfn}}
context_lock = threading.Lock()
pending_recovery = set()     # 正在等待 CP 重建信令的 UE（期间丢包）

running = True
_experiment_start = time.time()

print(f"[Stateful-UP] === User Plane Simulator (STATEFUL Architecture — Comparison) ===")
print(f"[Stateful-UP] State storage: IN-MEMORY ONLY (lost on Pod restart!)")
print(f"[Stateful-UP] Recovery delay (CP signaling simulation): {STATEFUL_RECOVERY_DELAY}s")
print(f"[Stateful-UP] UDP Port: {UDP_PORT}")


def request_context_from_cp(ue_id):
    """
    向 CP 发起上下文重建信令 ——「信令风暴」的来源。

    在真实有状态系统中：
    1. UP 发现未知 UE → 向 CP/AMF 发送 Context Request
    2. CP 查询 HSS/UDM，重建会话
    3. CP 向 UP 推送新上下文
    4. UP 恢复处理
    若有 N 个 UE 同时宕机恢复则产生 N 次信令对话。
    """
    print(f"[Stateful-UP] *** SIGNALING STORM EVENT *** "
          f"Unknown UE {ue_id}, requesting context from CP ({CP_SERVICE_URL})...")

    t_start = time.time()
    # 附加网络传输延迟模拟（信令往返趯）
    time.sleep(STATEFUL_RECOVERY_DELAY)

    try:
        resp = requests.get(f"{CP_SERVICE_URL}/context/{ue_id}", timeout=10)
    except Exception as e:
        print(f"[Stateful-UP] CP request failed for {ue_id}: {e}")
        return False, 0.0

    recovery_ms = (time.time() - t_start) * 1000

    if resp.status_code == 200:
        ctx = resp.json()
        with context_lock:
            context_store[ue_id] = {
                'teid': ctx['teid'], 'sec_key': ctx['sec_key'],
                'qos_profile': ctx['qos_profile'],
                'pdcp_sn': ctx['pdcp_sn'], 'hfn': ctx['hfn']
            }
        print(f"[Stateful-UP] CP re-established context for {ue_id}: "
              f"SN={ctx['pdcp_sn']}, recovery_time={recovery_ms:.1f}ms "
              f"(CP SIGNALING REQUIRED!)")
        return True, recovery_ms
    else:
        print(f"[Stateful-UP] CP cannot find context for {ue_id}: {resp.status_code}")
        return False, 0.0


def simulate_encryption_workload():
    _ = [x * 2 for x in range(100)]


def parse_ue_frame(data):
    if len(data) < 6:
        return None
    ue_id_len = data[0]
    if len(data) < 1 + ue_id_len + 4:
        return None
    ue_id = data[1:1 + ue_id_len].decode('utf-8', errors='replace')
    sn = struct.unpack("!I", data[1 + ue_id_len:1 + ue_id_len + 4])[0]
    payload = data[1 + ue_id_len + 4:]
    return ue_id, sn, payload


def data_plane_thread():
    global running
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("0.0.0.0", UDP_PORT))
    sock.settimeout(1.0)
    print(f"[Stateful-UP] UDP Socket listening on 0.0.0.0:{UDP_PORT}")

    packets_processed = 0
    signaling_events = 0
    total_recovery_ms = 0.0
    total_latency_us = 0.0

    # --- CSV 指标写入 ---
    csv_f = open(METRICS_FILE, 'w', newline='', buffering=1)
    csv_writer = csv.writer(csv_f)
    csv_writer.writerow([
        'elapsed_s', 'total_pkts', 'pkt_rate_pps', 'avg_latency_us',
        'cache_misses', 'recovery_events', 'last_recovery_ms', 'architecture'
    ])
    last_recovery_ms = [0.0]
    metrics_lock = threading.Lock()
    prev_pkts = [0]
    prev_latency = [0.0]

    def metrics_writer():
        while running:
            time.sleep(1.0)
            with metrics_lock:
                pkts = packets_processed
                lrec = last_recovery_ms[0]
                cumulative_lat = total_latency_us
            elapsed = time.time() - _experiment_start
            d_pkts = pkts - prev_pkts[0]
            d_lat = cumulative_lat - prev_latency[0]
            avg_lat = d_lat / d_pkts if d_pkts > 0 else 0.0
            csv_writer.writerow([
                f"{elapsed:.3f}", pkts, d_pkts, f"{avg_lat:.2f}",
                signaling_events, signaling_events, f"{lrec:.1f}", "stateful"
            ])
            prev_pkts[0] = pkts
            prev_latency[0] = cumulative_lat

    tm = threading.Thread(target=metrics_writer, daemon=True)
    tm.start()
    print(f"[Stateful-UP] Metrics CSV: {METRICS_FILE}")

    while running:
        try:
            data, addr = sock.recvfrom(4096)
        except socket.timeout:
            continue

        start_time = time.perf_counter()
        parsed = parse_ue_frame(data)
        if parsed is None:
            continue

        ue_id, ue_sn, payload = parsed

        # --- 有状态核心逻辑：内存查找，没有则触发信令 ---
        with context_lock:
            known = ue_id in context_store
            recovering = ue_id in pending_recovery

        if not known and not recovering:
            # 未知 UE，且不在恢复中 → 触发信令，后台线程处理，期间丢包
            signaling_events += 1
            with context_lock:
                pending_recovery.add(ue_id)

            def do_recovery(uid=ue_id):
                ok, rec_ms = request_context_from_cp(uid)
                with context_lock:
                    pending_recovery.discard(uid)
                if ok:
                    with metrics_lock:
                        last_recovery_ms[0] = rec_ms

            threading.Thread(target=do_recovery, daemon=True).start()
            # 丢弃当前包，等下一个包到来时上下文已就绪
            continue

        if recovering:
            # 仍在等待 CP 重建，继续丢包
            continue

        with context_lock:
            ctx = dict(context_store[ue_id])

        # --- 核心处理流水线 ---
        sn = int(ctx.get('pdcp_sn', 0))
        hfn = int(ctx.get('hfn', 0))

        simulate_encryption_workload()

        sn += 1
        if sn > PDCP_SN_MAX:
            sn = 0
            hfn += 1

        # 写回内存（不写 Redis，不写 DB，纯内存）
        with context_lock:
            if ue_id in context_store:
                context_store[ue_id]['pdcp_sn'] = sn
                context_store[ue_id]['hfn'] = hfn

        latency_us = (time.perf_counter() - start_time) * 1_000_000
        with metrics_lock:
            packets_processed += 1
            total_latency_us += latency_us

        # 回传 ACK
        ack = struct.pack("!I", sn)
        try:
            sock.sendto(ack, addr)
        except Exception:
            pass

        if packets_processed % 1000 == 0:
            print(f"[Stateful-UP] Packets: {packets_processed} | UE_SN: {ue_sn} | "
                  f"UP_SN: {sn:04d}, HFN: {hfn} | Latency: {latency_us:.2f}µs | "
                  f"SignalingEvents: {signaling_events}")

    sock.close()
    csv_f.close()


if __name__ == "__main__":
    try:
        t1 = threading.Thread(target=data_plane_thread, daemon=True)
        t1.start()
        t1.join()
    except KeyboardInterrupt:
        running = False
        print("[Stateful-UP] Shutting down...")
