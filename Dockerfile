FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
RUN mkdir -p /data

ENV DB_PATH=/data/probes.db \
    PORT=8000 \
    WEB_THREADS=16

EXPOSE 8000

CMD ["python", "wsgi.py"]
