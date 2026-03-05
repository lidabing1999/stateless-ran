import os
import time
import threading
import redis
import psycopg2 # CockroachDB 使用 Postgres 协议

# --- 实验配置参数 ---
UE_ID = "UE_10086"
SYNC_INTERVAL = 0.1  # T_sync: 每 100ms 异步写回一次 CockroachDB (论文里的 Write-Back 周期)
REDIS_SOCKET_PATH = "/app/redis-sock/redis.sock" # 容器内映射的 UDS 路径
DB_DSN = "postgresql://root@cockroachdb-service.default.svc.cluster.local:26257/defaultdb?sslmode=disable"

# --- 全局状态 ---
current_sn = 0
running = True

print(f"[Init] Connecting to Tier 1 (Redis UDS) at {REDIS_SOCKET_PATH}...")
try:
    r = redis.Redis(unix_socket_path=REDIS_SOCKET_PATH, decode_responses=True)
    r.ping()
    print("[Init] Tier 1 Connected!")
except Exception as e:
    print(f"[Error] Failed to connect to Redis UDS: {e}")
    exit(1)

def init_db():
    """初始化 Tier 2 数据库表"""
    conn = psycopg2.connect(DB_DSN)
    with conn.cursor() as cur:
        cur.execute("CREATE TABLE IF NOT EXISTS ue_context (ue_id STRING PRIMARY KEY, pdcp_sn INT);")
        cur.execute("INSERT INTO ue_context (ue_id, pdcp_sn) VALUES (%s, %s) ON CONFLICT (ue_id) DO NOTHING;", (UE_ID, 0))
    conn.commit()
    conn.close()

def data_plane_thread():
    """模拟高速数据面：处理数据包，极速更新本地 Redis (Tier 1)"""
    global current_sn, running
    print("[Data Plane] Started high-speed packet processing...")
    
    # 【恢复逻辑】启动时，先看看 Redis 里有没有，没有就去 DB 拉 (Read-Through)
    val = r.get(UE_ID)
    if val is None:
        print(f"[Recovery] Cache Miss! Pulling state from Tier 2 (CockroachDB)...")
        conn = psycopg2.connect(DB_DSN)
        with conn.cursor() as cur:
            cur.execute("SELECT pdcp_sn FROM ue_context WHERE ue_id = %s;", (UE_ID,))
            res = cur.fetchone()
            start_sn = res[0] if res else 0
        conn.close()
        r.set(UE_ID, start_sn)
        print(f"[Recovery] State loaded. Resuming from SN: {start_sn}")
    
    # 模拟飞速收发包
    while running:
        # 原子自增，记录微秒级延迟
        start_time = time.time()
        current_sn = r.incr(UE_ID)
        latency_us = (time.time() - start_time) * 1_000_000
        
        # 每处理 1000 个包打印一次，防止日志刷屏
        if current_sn % 1000 == 0:
            print(f"[Data Plane] Processed packet. SN={current_sn}, Latency={latency_us:.2f} µs")
        
        # 极短休眠，模拟高吞吐量
        time.sleep(0.001)

def async_sync_thread():
    """模拟控制面后台线程：周期性将脏数据写入 CockroachDB (Tier 2 Write-Back)"""
    global running
    print(f"[Sync Thread] Started asynchronous write-back (T_sync = {SYNC_INTERVAL}s)...")
    
    conn = psycopg2.connect(DB_DSN)
    while running:
        time.sleep(SYNC_INTERVAL)
        # 获取最新的 SN
        latest_sn = r.get(UE_ID)
        if latest_sn:
            # 批量写入远端 DB (这里记录下毫秒级延迟，用于论文对比图)
            start_time = time.time()
            with conn.cursor() as cur:
                cur.execute("UPSERT INTO ue_context (ue_id, pdcp_sn) VALUES (%s, %s);", (UE_ID, latest_sn))
            conn.commit()
            latency_ms = (time.time() - start_time) * 1000
            # print(f"[Sync Thread] DB Write-Back successful. Saved SN={latest_sn}, DB_Latency={latency_ms:.2f} ms")

if __name__ == "__main__":
    init_db()
    
    t1 = threading.Thread(target=data_plane_thread)
    t2 = threading.Thread(target=async_sync_thread)
    
    t1.start()
    t2.start()
    
    try:
        t1.join()
        t2.join()
    except KeyboardInterrupt:
        running = False
        print("Shutting down...")