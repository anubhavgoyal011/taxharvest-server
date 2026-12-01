# Small, non-root image. Works on Cloud Run, Fly.io, Render, or any container host.
FROM python:3.13-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 TH_ENV=prod TH_HOST=0.0.0.0
WORKDIR /app
COPY requirements.txt .
RUN pip install --require-hashes -r requirements.txt
COPY rules ./rules
COPY src ./src
ENV PYTHONPATH=/app/src
RUN useradd --uid 10001 --no-create-home app
USER 10001
EXPOSE 8080
CMD ["python", "-m", "taxharvest_server"]
