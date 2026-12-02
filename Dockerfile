FROM python:3.12-slim

# espeak-ng: text-to-speech for the news brief outside macOS (where `say` is used)
RUN apt-get update \
 && apt-get install -y --no-install-recommends espeak-ng tzdata \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py .
COPY static ./static

ENV RR_DATA_DIR=/data \
    RR_PORT=8765 \
    PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 8765

HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import urllib.request;urllib.request.urlopen('http://localhost:8765/api/version')"
CMD ["sh", "-c", "uvicorn app:app --host 0.0.0.0 --port ${RR_PORT}"]
