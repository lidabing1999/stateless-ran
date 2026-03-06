"""
CP Simulator (控制面模拟器)
===========================
模拟 AMF/SMF/CU-CP，负责：
1. 接收 UE 的 PDU Session 建立请求
2. 分配上下文（TEID、密钥、QoS、初始 SN=0）
3. 将上下文写入 Tier 2 (CockroachDB) —— 这是无状态基石
4. 返回 UP Service 入口地址给 UE

CP 拥有对 CockroachDB 的绝对写入权，UP 只做 Read-Through。
"""

import os
import json
import random
import string
import psycopg2
from http.server import HTTPServer, BaseHTTPRequestHandler

# --- 配置 ---
CP_PORT = int(os.environ.get("CP_PORT", 8080))
DB_DSN = os.environ.get("DB_DSN",
    "postgresql://root@cockroachdb-service.default.svc.cluster.local:26257/defaultdb?sslmode=disable")
UP_SERVICE_HOST = os.environ.get("UP_SERVICE_HOST", "up-service")
UP_SERVICE_PORT = int(os.environ.get("UP_SERVICE_PORT", 9090))


def init_db():
    """初始化 CockroachDB，创建 ue_context 表（如不存在）"""
    conn = psycopg2.connect(DB_DSN)
    with conn.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS ue_context (
                ue_id STRING PRIMARY KEY,
                teid STRING,
                sec_key STRING,
                qos_profile STRING,
                pdcp_sn INT,
                hfn INT
            );
        """)
    conn.commit()
    conn.close()
    print("[CP] Tier 2 Database initialized.")


def allocate_teid():
    """分配随机 TEID"""
    return f"TEID_{random.randint(1000, 9999)}"


def generate_sec_key():
    """生成随机加密密钥"""
    return "KEY_" + ''.join(random.choices(string.hexdigits[:16], k=8)).upper()


def create_session(ue_id):
    """为 UE 分配完整上下文并写入 CockroachDB"""
    teid = allocate_teid()
    sec_key = generate_sec_key()
    qos_profile = "URLLC"
    initial_sn = 0
    initial_hfn = 0

    conn = psycopg2.connect(DB_DSN)
    with conn.cursor() as cur:
        # UPSERT：如果 UE 已存在则重置（模拟新会话建立）
        cur.execute("""
            INSERT INTO ue_context (ue_id, teid, sec_key, qos_profile, pdcp_sn, hfn)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (ue_id) DO UPDATE SET
                teid = EXCLUDED.teid,
                sec_key = EXCLUDED.sec_key,
                qos_profile = EXCLUDED.qos_profile,
                pdcp_sn = EXCLUDED.pdcp_sn,
                hfn = EXCLUDED.hfn;
        """, (ue_id, teid, sec_key, qos_profile, initial_sn, initial_hfn))
    conn.commit()
    conn.close()

    ctx = {
        "ue_id": ue_id,
        "teid": teid,
        "sec_key": sec_key,
        "qos_profile": qos_profile,
        "pdcp_sn": initial_sn,
        "hfn": initial_hfn,
    }
    print(f"[CP] Session created for {ue_id}: TEID={teid}, QoS={qos_profile}, SN=0")
    return ctx


class CPHandler(BaseHTTPRequestHandler):
    """HTTP 请求处理器"""

    def do_POST(self):
        if self.path == "/pdu-session/establish":
            self._handle_establish()
        else:
            self._send_json(404, {"error": "Not Found"})

    def do_GET(self):
        if self.path == "/health":
            self._send_json(200, {"status": "healthy", "role": "CP Simulator"})
        elif self.path.startswith("/context/"):
            self._handle_context_query()
        else:
            self._send_json(404, {"error": "Not Found"})

    def _handle_context_query(self):
        """有状态 UP 宕机重启后发起的上下文重建信令。
        这正是传统有状态架构的「信令风暴」来源：
        每个宕机的 UP 都需要为每个活跃 UE 重新向 CP 申请に次信令。"""
        ue_id = self.path[len("/context/"):]
        if not ue_id:
            self._send_json(400, {"error": "Missing ue_id"})
            return

        print(f"[CP] *** SIGNALING REQUEST *** Stateful UP requesting context for {ue_id}")
        conn = psycopg2.connect(DB_DSN)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT teid, sec_key, qos_profile, pdcp_sn, hfn FROM ue_context WHERE ue_id = %s;",
                    (ue_id,))
                res = cur.fetchone()
        finally:
            conn.close()

        if res:
            ctx = {
                "ue_id": ue_id,
                "teid": res[0], "sec_key": res[1], "qos_profile": res[2],
                "pdcp_sn": res[3], "hfn": res[4]
            }
            print(f"[CP] Context pushed to Stateful-UP for {ue_id}: TEID={res[0]}, SN={res[3]}")
            self._send_json(200, ctx)
        else:
            print(f"[CP] WARNING: No context found for {ue_id}")
            self._send_json(404, {"error": "Context not found", "ue_id": ue_id})

    def _handle_establish(self):
        """处理 PDU Session Establishment Request"""
        content_length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(content_length)
        try:
            req = json.loads(body)
        except (json.JSONDecodeError, ValueError):
            self._send_json(400, {"error": "Invalid JSON"})
            return

        ue_id = req.get("ue_id")
        if not ue_id:
            self._send_json(400, {"error": "Missing ue_id"})
            return

        # 核心：分配资源并写入 CockroachDB
        ctx = create_session(ue_id)

        response = {
            "status": "accepted",
            "ue_id": ctx["ue_id"],
            "teid": ctx["teid"],
            "qos_profile": ctx["qos_profile"],
            "up_service_host": UP_SERVICE_HOST,
            "up_service_port": UP_SERVICE_PORT,
            "message": "PDU Session Established. UP is stateless — context stored in Tier 2."
        }
        print(f"[CP] PDU Session Establishment Accept sent to {ue_id}")
        self._send_json(200, response)

    def _send_json(self, code, data):
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

    def log_message(self, format, *args):
        """覆盖默认日志格式"""
        print(f"[CP HTTP] {args[0]}")


if __name__ == "__main__":
    init_db()
    server = HTTPServer(("0.0.0.0", CP_PORT), CPHandler)
    print(f"[CP] Control Plane Simulator listening on port {CP_PORT}")
    print(f"[CP] UP Service endpoint: {UP_SERVICE_HOST}:{UP_SERVICE_PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("[CP] Shutting down...")
        server.server_close()
