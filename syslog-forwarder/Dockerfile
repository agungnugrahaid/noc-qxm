FROM python:3.11-slim
WORKDIR /app

# psycopg2 for the curated-event classifier (migration 030). The Loki path has
# no database dependency -- if this is unavailable the forwarder still ships
# logs, it just stores nothing.
RUN pip install --no-cache-dir psycopg2-binary==2.9.9

COPY forwarder.py .

CMD ["python3", "-u", "forwarder.py"]
