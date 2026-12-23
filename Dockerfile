FROM python:3.11-alpine
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
RUN apk add --no-cache ffmpeg ca-certificates
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py .
ENV PORT=10000
EXPOSE 10000
CMD ["sh", "-c", "exec uvicorn app:app --host 0.0.0.0 --port ${PORT:-10000} --workers 1"]
