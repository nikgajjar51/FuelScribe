FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends tesseract-ocr tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system fuelscribe \
    && useradd --system --gid fuelscribe --home-dir /app fuelscribe

# Pillow creates rotated, enlarged, and contrast-adjusted variants before OCR.
RUN pip install --no-cache-dir Pillow

WORKDIR /app
COPY app.py config.py telegram_api.py ocr.py drafts.py history.py handlers.py draft_store.py records.py /app/
RUN mkdir -p /data \
    && chown -R fuelscribe:fuelscribe /app /data

USER fuelscribe
CMD ["python", "-u", "/app/app.py"]
