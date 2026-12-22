# syntax=docker/dockerfile:1
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV PYTHONPATH=/app/src

WORKDIR /app
COPY requirements.txt /app/
RUN pip install --no-cache-dir -r requirements.txt

COPY . /app/

# data volume for sqlite db
VOLUME ["/app/data"]

ENV PORT=3001
EXPOSE 3001

# Each check starts Python, which is slow on a small NAS. Checks are frequent only while starting, so deploys
# finish quickly; the start period matches how long a deploy waits.
HEALTHCHECK --interval=5m --timeout=30s --start-period=180s --start-interval=10s --retries=3 \
  CMD ["python","-c","import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('PORT','3001')+'/healthz', timeout=5)"]

WORKDIR /app/src
CMD ["python","-m","discord_app.main"]
