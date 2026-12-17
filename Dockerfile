FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    PD_DATA_DIR=/data PD_SEED_DEMO=1 PD_WORKER_THREADS=2 PORT=7860

RUN apt-get update && apt-get install -y --no-install-recommends libgl1 libglib2.0-0 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY static ./static
COPY fixtures ./fixtures
# Download and load the OCR models at build time so the first upload does not wait on a model download.
RUN python -c "from app.extraction.ocr import warm_up; warm_up()"

# The app user owns the OCR model directory too, in case a model is ever fetched at runtime.
RUN useradd -m -u 1000 pd && mkdir -p /data && chown -R pd /data /app \
    && chown -R pd "$(python -c 'import os, rapidocr; print(os.path.join(os.path.dirname(rapidocr.__file__), "models"))')"
USER pd
EXPOSE 7860
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT} --proxy-headers --forwarded-allow-ips='*'"]
