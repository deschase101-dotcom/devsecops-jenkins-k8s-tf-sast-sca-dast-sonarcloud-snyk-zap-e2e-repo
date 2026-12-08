FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY kalshi_bot ./kalshi_bot

RUN useradd --uid 10001 --create-home bot && mkdir -p /app/data && chown bot /app/data
USER bot
ENV BOT_DATA_DIR=/app/data
VOLUME ["/app/data"]

HEALTHCHECK --interval=10m --timeout=10s \
  CMD python -c "import sqlite3,glob,datetime as d,sys;f=glob.glob('/app/data/ledger-*.sqlite');v=sqlite3.connect(f[0]).execute(\"select v from kv where k='last_tick'\").fetchone() if f else None;sys.exit(0 if v and (d.datetime.now(d.timezone.utc)-d.datetime.fromisoformat(v[0])).total_seconds()<3600 else 1)"

ENTRYPOINT ["python", "-m", "kalshi_bot"]
CMD ["run"]
