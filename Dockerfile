FROM python:3.12-slim
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd -g 10001 hub && useradd -u 10001 -g hub -M hub \
    && install -d -o hub -g hub /data \
    && install -o hub -g hub -m 0644 /dev/null /data/.volume-ready
RUN pip install --no-cache-dir icalendar==6.3.2
COPY --chown=10001:10001 app.py incident_store.py service_monitor.py study*.py /app/
COPY --chown=10001:10001 web /app/web
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 OPS_DB=/data/monitor.sqlite3
USER 10001:10001
ENTRYPOINT ["python", "app.py"]
