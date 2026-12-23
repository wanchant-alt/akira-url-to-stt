FROM python:3.11-alpine
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PYTHONDONTWRITEBYTECODE=1 \
    TMPDIR=/tmp STT_CACHE_DIR=/tmp/stt_jobs HOME=/tmp
RUN apk add --no-cache ffmpeg ca-certificates
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py demo_data.json ./
# Hugging Face Spaces runs the container as non-root uid 1000; keep everything readable.
RUN chmod -R a+rX /app && mkdir -p /tmp/stt_jobs && chmod 1777 /tmp
ENV PORT=7860
EXPOSE 7860
CMD ["sh", "-c", "exec uvicorn app:app --host 0.0.0.0 --port ${PORT:-7860} --workers 1"]
