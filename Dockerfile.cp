FROM python:3.9-slim

WORKDIR /app

RUN pip install psycopg2-binary

COPY cp_simulator.py /app/

CMD ["python", "-u", "cp_simulator.py"]
