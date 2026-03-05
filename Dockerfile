FROM python:3.9-slim

WORKDIR /app

# 安装必要的库 (psycopg2-binary 是为了连接 postgres/cockroach)
RUN pip install redis psycopg2-binary

# 将模拟器代码复制进去
COPY up_simulator.py /app/

# 运行脚本
CMD ["python", "-u", "up_simulator.py"]