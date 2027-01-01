# cmcc-cloud-alive slim multi-arch Docker image (python:3.12-alpine)
# Flattened runtime for small-flash routers using the vfs storage driver.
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

FROM python:3.12-alpine AS runtime

# Non-root runtime user (uid 10001) + minimal runtime libs & Asia/Shanghai tzdata
RUN apk add --no-cache tzdata libffi \
    && cp /usr/share/zoneinfo/Asia/Shanghai /etc/localtime \
    && echo "Asia/Shanghai" > /etc/timezone \
    && mkdir -p /tmp/tzkeep/Asia \
    && cp /usr/share/zoneinfo/Asia/Shanghai /tmp/tzkeep/Asia/Shanghai \
    && cp /usr/share/zoneinfo/UTC /tmp/tzkeep/UTC \
    && rm -rf /usr/share/zoneinfo/* \
    && mv /tmp/tzkeep/* /usr/share/zoneinfo/ \
    && rm -rf /tmp/tzkeep \
    && addgroup -S -g 10001 cmcc \
    && adduser -S -D -u 10001 -G cmcc -h /data -s /sbin/nologin cmcc \
    && mkdir -p /data /app/docker \
    && chown -R cmcc:cmcc /data /app

COPY --from=builder /install /usr/local
COPY --chown=cmcc:cmcc docker/__init__.py docker/entrypoint.sh docker/webui_placeholder.py /app/docker/

# Strip build/idle/pip bloat and flatten into /out for a 1-layer vfs-friendly image
RUN chmod +x /app/docker/entrypoint.sh \
    && rm -rf /usr/local/lib/python3.12/ensurepip \
              /usr/local/lib/python3.12/idlelib \
              /usr/local/lib/python3.12/tkinter \
              /usr/local/lib/python3.12/turtledemo \
              /usr/local/lib/python3.12/pydoc_data \
              /usr/local/lib/python3.12/site-packages/pip* \
              /usr/local/lib/python3.12/site-packages/setuptools* \
              /usr/local/lib/python3.12/site-packages/wheel* \
              /usr/local/bin/pip* \
              /usr/include /usr/local/include /usr/share/man /usr/share/doc /var/cache/apk/* \
    && find /usr/local/lib/python3.12 -type d -name "__pycache__" -exec rm -rf {} + \
    && python -m compileall -q -j 1 /usr/local/lib/python3.12/site-packages/cmcc_cloud_alive \
    && mkdir -p /out/proc /out/sys /out/dev /out/tmp /out/run \
    && chmod 1777 /out/tmp \
    && for d in app bin data etc home lib lib64 opt root sbin usr var; do [ -e "/$d" ] && cp -a "/$d" /out/; done

FROM scratch
WORKDIR /data
COPY --from=runtime /out /

ENV PATH=/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    LANG=C.UTF-8 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    HOME=/data \
    CMCC_ALIVE_HOME=/data \
    CMCC_ORCH_BACKEND=thread \
    CMCC_CARD_LOG_LINES=80 \
    CMCC_RESUME_GAP_SEC=10 \
    CMCC_WEBUI_HOST=0.0.0.0 \
    CMCC_WEBUI_PORT=8080

USER cmcc
EXPOSE 8080
ENTRYPOINT ["/app/docker/entrypoint.sh"]
CMD ["webui"]
