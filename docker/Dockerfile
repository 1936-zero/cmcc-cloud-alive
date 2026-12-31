# cmcc-cloud-alive slim multi-arch Docker image (python:3.12-alpine)
# Shares base layer with ecloud-cmsszte-alive on small-flash routers (OpenWrt/ImmortalWrt) & fnOS.
FROM python:3.12-alpine AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /src
COPY pyproject.toml README.md ./
COPY cmcc_cloud_alive ./cmcc_cloud_alive

# musllinux wheels are used when available; build tools live only in builder stage
RUN apk add --no-cache gcc musl-dev libffi-dev openssl-dev \
    && pip install --prefix=/install ".[web]" \
    && find /install -type d -name "__pycache__" -exec rm -rf {} + \
    && find /install -type d -name "tests" -exec rm -rf {} +

FROM python:3.12-alpine

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    HOME=/data \
    CMCC_ALIVE_HOME=/data \
    CMCC_WEBUI_HOST=0.0.0.0 \
    CMCC_WEBUI_PORT=8080

# Non-root runtime user (uid 10001) + timezone & libffi runtime
RUN apk add --no-cache tzdata libffi \
    && addgroup -S -g 10001 cmcc \
    && adduser -S -D -u 10001 -G cmcc -h /data -s /sbin/nologin cmcc \
    && mkdir -p /data /app/docker \
    && chown -R cmcc:cmcc /data /app

COPY --from=builder /install /usr/local
WORKDIR /app
COPY --chown=cmcc:cmcc docker/__init__.py docker/entrypoint.sh docker/webui_placeholder.py ./docker/
RUN chmod +x /app/docker/entrypoint.sh

USER cmcc
WORKDIR /data
EXPOSE 8080
ENTRYPOINT ["/app/docker/entrypoint.sh"]
CMD ["webui"]
