"""
UP Simulator v2.0 (数据面模拟器 — 无状态架构)
================================================
绑定 Redis UDS 的数据处理组件，通过 UDP Socket 接收 UE 真实报文。

架构核心：
- Tier 1 (Hot State): Redis UDS — 微秒级读写 PDCP SN/HFN
- Tier 2 (Cold State): CockroachDB — 全局持久化，CP 写入的上下文来源
- Read-Through: Cache Miss 时自动从 CockroachDB 拉取上下文 → 无状态自愈
- Async Write-Back: 后台线程每 T_sync 将热状态刷入 CockroachDB

与 v1.2 的区别：
- 不再自产自销数据，改为 UDP 监听真实 UE 报文
- 支持多 UE（按 UE_ID 路由上下文）
- 宕机后新 Pod 自动通过 Read-Through 恢复
"""

import os
import csv
import time
import struct
import socket
import threading
import redis
import psycopg2

# --- 实验配置参数 ---
UDP_PORT = int(os.environ.get("UDP_PORT", 9090))
SYNC_INTERVAL = 0.1  # T_sync: 异步写回周期 100ms
REDIS_SOCKET_PATH = "/app/redis-sock/redis.sock"
DB_DSN = "postgresql://root@cockroachdb-service.default.svc.cluster.local:26257/defaultdb?sslmode=disable"
METRICS_FILE = os.environ.get("METRICS_FILE", "/tmp/up_metrics.csv")

# 5G PDCP 协议参数
PDCP_SN_MAX = 4095  # 12-bit SN，超过则翻转，HFN 进位

# --- 全局状态 ---
running = True
active_ues = set()
active_ues_lock = threading.Lock()
_experiment_start = time.time()

print(f"[Init] Connecting to Tier 1 (Redis UDS) at {REDIS_SOCKET_PATH}...")
try:
    r = redis.Redis(unix_socket_path=REDIS_SOCKET_PATH, decode_responses=True)
    r.ping()
    print("[Init] Tier 1 Connected!")
except Exception as e:
    print(f"[Error] Failed to connect to Redis UDS: {e}")
    exit(1)


def read_through(ue_id):
    """Read-Through: 从 CockroachDB 拉取完整上下文到 Redis — 无状态自愈的核心
    返回: (success: bool, recovery_ms: float)
    """
    print(f"[Recovery] Cache Miss for {ue_id}! Pulling context from CockroachDB...")
    t0 = time.time()
    conn = psycopg2.connect(DB_DSN)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT teid, sec_key, qos_profile, pdcp_sn, hfn FROM ue_context WHERE ue_id = %s;",
                (ue_id,))
            res = cur.fetchone()
            rec_ms = (time.time() - t0) * 1000
            if res:
                context_dict = {
                    'teid': res[0], 'sec_key': res[1], 'qos_profile': res[2],
                    'pdcp_sn': res[3], 'hfn': res[4]
                }
                r.hset(ue_id, mapping=context_dict)
                print(f"[Recovery] Context loaded for {ue_id}: SN={res[3]}, HFN={res[4]}, "
                      f"TEID={res[0]}, QoS={res[2]}")
                return True, rec_ms
            else:
                print(f"[Recovery] WARNING: No context in DB for {ue_id}, dropping packet")
                return False, rec_ms
    finally:
        conn.close()


def simulate_encryption_workload():
    """模拟真实的基站 CPU 开销：加密和包头压缩 (约 5~10 微秒)"""
    _ = [x * 2 for x in range(100)]


def parse_ue_frame(data):
    """解析 UE 发来的 UDP 帧
    帧格式: [ue_id_len(1B)][ue_id(variable)][sn(4B big-endian)][payload...]
    返回 (ue_id, sn, payload) 或 None"""
    if len(data) < 6:  # 最小: 1 + 1 + 4
        return None
    ue_id_len = data[0]
    if len(data) < 1 + ue_id_len + 4:
        return None
    ue_id = data[1:1 + ue_id_len].decode('utf-8', errors='replace')
    sn = struct.unpack("!I", data[1 + ue_id_len:1 + ue_id_len + 4])[0]
    payload = data[1 + ue_id_len + 4:]
    return ue_id, sn, payload


def data_plane_thread():
    """UDP 数据面：接收 UE 真实报文，执行 Read-Through -> 加密 -> SN 更新"""
    global running
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("0.0.0.0", UDP_PORT))
    sock.settimeout(1.0)  # 1s 超时，方便检查 running 标志
    print(f"[Data Plane] UDP Socket listening on 0.0.0.0:{UDP_PORT}")

    packets_processed = 0
    cache_misses = 0
    recovery_events = 0
    total_recovery_ms = 0.0
    total_latency_us = 0.0
    period_pkts = 0

    # --- CSV 指标写入线程 ---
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
                cache_misses, recovery_events, f"{lrec:.1f}", "stateless"
            ])
            prev_pkts[0] = pkts
            prev_latency[0] = cumulative_lat

    tm = threading.Thread(target=metrics_writer, daemon=True)
    tm.start()
    print(f"[Data Plane] Metrics CSV: {METRICS_FILE}")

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

        # --- Read-Through 逻辑 ---
        if not r.exists(ue_id):
            cache_misses += 1
            recovery_events += 1
            ok, rec_ms = read_through(ue_id)
            if not ok:
                continue
            with metrics_lock:
                last_recovery_ms[0] = rec_ms
            print(f"[Data Plane] *** RECOVERY EVENT #{recovery_events} *** "
                  f"{ue_id} via Read-Through in {rec_ms:.1f}ms (zero signaling!)")

        # 注册活跃 UE
        with active_ues_lock:
            active_ues.add(ue_id)

        # --- 核心处理流水线 ---
        ctx = r.hgetall(ue_id)
        sn = int(ctx.get('pdcp_sn', 0))
        hfn = int(ctx.get('hfn', 0))

        simulate_encryption_workload()

        sn += 1
        if sn > PDCP_SN_MAX:
            sn = 0
            hfn += 1
            r.hset(ue_id, mapping={'pdcp_sn': sn, 'hfn': hfn})
        else:
            r.hset(ue_id, 'pdcp_sn', sn)

        latency_us = (time.perf_counter() - start_time) * 1_000_000
        with metrics_lock:
            packets_processed += 1
            total_latency_us += latency_us

        # --- 回传 ACK 给 UE ---
        ack = struct.pack("!I", sn)
        try:
            sock.sendto(ack, addr)
        except Exception:
            pass

        # --- 周期性统计 ---
        if packets_processed % 1000 == 0:
            print(f"[Data Plane] Packets: {packets_processed} | UE_SN: {ue_sn} | "
                  f"UP_SN: {sn:04d}, HFN: {hfn} | Latency: {latency_us:.2f}µs | "
                  f"CacheMiss: {cache_misses}, Recoveries: {recovery_events}")

    sock.close()
    csv_f.close()


def async_sync_thread():
    """后台异步线程：每 T_sync 将所有活跃 UE 的热状态刷入 CockroachDB"""
    global running
    print(f"[Sync Thread] Started asynchronous write-back (T_sync = {SYNC_INTERVAL}s)...")

    conn = psycopg2.connect(DB_DSN)
    while running:
        time.sleep(SYNC_INTERVAL)

        # 获取当前活跃 UE 快照
        with active_ues_lock:
            ues = list(active_ues)

        for ue_id in ues:
            sn = r.hget(ue_id, 'pdcp_sn')
            hfn = r.hget(ue_id, 'hfn')
            if sn is not None and hfn is not None:
                with conn.cursor() as cur:
                    cur.execute("""
                        UPDATE ue_context SET pdcp_sn = %s, hfn = %s WHERE ue_id = %s;
                    """, (int(sn), int(hfn), ue_id))
                conn.commit()
    conn.close()


if __name__ == "__main__":
    print(f"[UP] === User Plane Simulator v2.0 (Stateless Architecture) ===")
    print(f"[UP] UDP Port: {UDP_PORT}, Sync Interval: {SYNC_INTERVAL}s")
    print(f"[UP] Redis UDS: {REDIS_SOCKET_PATH}")
    print(f"[UP] CockroachDB: {DB_DSN}")

    t1 = threading.Thread(target=data_plane_thread, daemon=True)
    t2 = threading.Thread(target=async_sync_thread, daemon=True)

    t1.start()
    t2.start()

    try:
        t1.join()
        t2.join()
    except KeyboardInterrupt:
        running = False
        print("[UP] Shutting down...")
