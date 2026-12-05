
FROM python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

COPY api-requirements.txt .
RUN pip install --no-cache-dir -r api-requirements.txt

COPY . .

EXPOSE 8000

# The MySQL/TiDB CA is never baked into this image: certs/ is docker-ignored.
# Render mounts secret files at /etc/secrets/<filename>, so set MYSQL_SSL_CA to
# that path instead (see .env.example). The container runs as root, which can
# read the mount; a future non-root USER must also join group 1000.
CMD ["sh", "-c", "uvicorn api:app --host 0.0.0.0 --port ${PORT:-8000}"]
