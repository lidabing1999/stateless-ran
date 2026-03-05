import os
import time
import threading
import redis
import psycopg2

# --- 实验配置参数 ---
UE_ID = "UE_10086"
SYNC_INTERVAL = 0.1  # T_sync: 异步写回周期 100ms
REDIS_SOCKET_PATH = "/app/redis-sock/redis.sock"
DB_DSN = "postgresql://root@cockroachdb-service.default.svc.cluster.local:26257/defaultdb?sslmode=disable"

# 5G PDCP 协议参数
PDCP_SN_MAX = 4095  # 假设使用 12-bit SN，最大值 4095，超过则翻转，HFN 进位

# --- 全局状态 ---
running = True

print(f"[Init] Connecting to Tier 1 (Redis UDS) at {REDIS_SOCKET_PATH}...")
try:
    # decode_responses=True 确保我们取出来的是字符串而不是 bytes
    r = redis.Redis(unix_socket_path=REDIS_SOCKET_PATH, decode_responses=True)
    r.ping()
    print("[Init] Tier 1 Connected!")
except Exception as e:
    print(f"[Error] Failed to connect to Redis UDS: {e}")
    exit(1)

def init_db():
    """初始化 Tier 2 数据库，定义真实的 CU-UP 混合上下文结构"""
    conn = psycopg2.connect(DB_DSN)
    with conn.cursor() as cur:
        # 创建包含冷热状态的宽表
        cur.execute("""
            CREATE TABLE IF NOT EXISTS ue_context (
                ue_id STRING PRIMARY KEY,
                teid STRING,         -- 冷状态：GTP-U 隧道端点标识
                sec_key STRING,      -- 冷状态：加密密钥
                qos_profile STRING,  -- 冷状态：QoS 规则
                pdcp_sn INT,         -- 热状态：PDCP 序列号
                hfn INT              -- 热状态：超帧号
            );
        """)
        # 注入初始“冷状态”配置（模拟控制面 CU-CP 下发的信令）。
        # 注意：使用 ON CONFLICT DO NOTHING，绝不覆盖已有的热状态备份！
        cur.execute("""
            INSERT INTO ue_context (ue_id, teid, sec_key, qos_profile, pdcp_sn, hfn) 
            VALUES (%s, %s, %s, %s, %s, %s) 
            ON CONFLICT (ue_id) DO NOTHING;
        """, (UE_ID, "TEID_9999", "KEY_A1B2C3D4", "QFI_9", 0, 0))
    conn.commit()
    conn.close()
    print("[Init] Tier 2 Database checked and seeded.")

def simulate_encryption_workload():
    """模拟真实的基站 CPU 开销：执行虚拟的加密和包头压缩动作 (约 5~10 微秒)"""
    _ = [x * 2 for x in range(100)] # 简单的计算空转

def data_plane_thread():
    """模拟高速数据面：处理数据包流水线"""
    global running
    print("[Data Plane] Started high-speed packet processing pipeline...")
    
    # 【恢复与预热逻辑 Read-Through】
    if not r.exists(UE_ID):
        print(f"[Recovery] Cache Miss! Pulling full context from CockroachDB...")
        conn = psycopg2.connect(DB_DSN)
        with conn.cursor() as cur:
            cur.execute("SELECT teid, sec_key, qos_profile, pdcp_sn, hfn FROM ue_context WHERE ue_id = %s;", (UE_ID,))
            res = cur.fetchone()
            if res:
                # 将从 DB 拉取的完整上下文写入 Redis Hash
                context_dict = {
                    'teid': res[0], 'sec_key': res[1], 'qos_profile': res[2],
                    'pdcp_sn': res[3], 'hfn': res[4]
                }
                r.hset(UE_ID, mapping=context_dict)
                print(f"[Recovery] Context loaded. Resuming from SN: {res[3]}, HFN: {res[4]}")
        conn.close()

    # --- 核心流水线 ---
    packets_processed = 0
    while running:
        start_time = time.perf_counter()
        
        # 步骤 1：读取当前上下文 (模拟查表)
        ctx = r.hgetall(UE_ID)
        sn = int(ctx.get('pdcp_sn', 0))
        hfn = int(ctx.get('hfn', 0))
        sec_key = ctx.get('sec_key')
        
        # 步骤 2：模拟基于 key, sn, hfn 的加密运算开销
        simulate_encryption_workload()
        
        # 步骤 3：状态流转 (SN自增逻辑)
        sn += 1
        if sn > PDCP_SN_MAX:
            sn = 0       # SN 翻转
            hfn += 1     # 超帧号进位
            # 步骤 4：写回 Redis (同时更新 SN 和 HFN)
            r.hset(UE_ID, mapping={'pdcp_sn': sn, 'hfn': hfn})
        else:
            # 步骤 4：写回 Redis (极速更新单个字段)
            r.hset(UE_ID, 'pdcp_sn', sn)
            
        latency_us = (time.perf_counter() - start_time) * 1_000_000
        packets_processed += 1
        
        if packets_processed % 1000 == 0:
            print(f"[Data Plane] Packets: {packets_processed} | SN: {sn:04d}, HFN: {hfn} | Pipe_Latency: {latency_us:.2f} µs")
        
        time.sleep(0.001) # 维持发包速率

def async_sync_thread():
    """模拟控制面后台线程：仅将 '热状态' 异步写回远端"""
    global running
    print(f"[Sync Thread] Started asynchronous write-back (T_sync = {SYNC_INTERVAL}s)...")
    
    conn = psycopg2.connect(DB_DSN)
    while running:
        time.sleep(SYNC_INTERVAL)
        # 只从 Redis 读取需要持久化的热状态 (节省总线带宽)
        sn = r.hget(UE_ID, 'pdcp_sn')
        hfn = r.hget(UE_ID, 'hfn')
        
        if sn is not None and hfn is not None:
            # 执行热状态增量更新
            with conn.cursor() as cur:
                cur.execute("""
                    UPDATE ue_context 
                    SET pdcp_sn = %s, hfn = %s 
                    WHERE ue_id = %s;
                """, (int(sn), int(hfn), UE_ID))
            conn.commit()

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