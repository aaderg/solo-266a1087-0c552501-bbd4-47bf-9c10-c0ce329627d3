FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    VOLUME_ROOT=/data \
    HOST=0.0.0.0 \
    PORT=8080 \
    MAX_UPLOAD_BYTES=67108864 \
    DEFAULT_MAX_UNCOMPRESSED=536870912

RUN useradd --system --uid 10001 --home /app --shell /usr/sbin/nologin mountvol \
    && mkdir -p /app /data && chown -R mountvol:mountvol /app /data

WORKDIR /app
COPY app/ /app/

USER mountvol
EXPOSE 8080

HEALTHCHECK --interval=15s --timeout=3s --start-period=5s --retries=3 \
  CMD python3 -I -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=2).status==200 else 1)"

ENTRYPOINT ["python3", "-I", "/app/server.py"]
