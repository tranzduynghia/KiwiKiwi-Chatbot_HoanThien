FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin" \
    PORT=10000

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
 && (pip list --format=freeze | grep -i -E "^(google-genai|discord.py|pymongo|fastapi|uvicorn|httpx|socksio|aiohttp-socks|pydantic|cryptography|nh3)==" || true)

RUN set -eux \
 && apt-get update \
 && apt-get install -y --no-install-recommends curl ca-certificates \
 && curl -fsSL --retry 3 --retry-delay 2 -o /usr/local/bin/wgcf https://github.com/ViRb3/wgcf/releases/latest/download/wgcf_2.3.1_linux_amd64 \
 && curl -fsSL --retry 3 --retry-delay 2 -o /tmp/wireproxy.tar.gz https://github.com/windtf/wireproxy/releases/latest/download/wireproxy_linux_amd64.tar.gz \
 && tar -xzf /tmp/wireproxy.tar.gz -C /usr/local/bin wireproxy \
 && rm -f /tmp/wireproxy.tar.gz \
 && chmod 0755 /usr/local/bin/wgcf /usr/local/bin/wireproxy \
 && rm -rf /var/lib/apt/lists/*

ARG TARGETARCH
RUN set -eux \
 && ARCH="${TARGETARCH:-$(dpkg --print-architecture)}" \
 && case "${ARCH}" in amd64|x86_64) ARCH=amd64 ;; arm64|aarch64) ARCH=arm64 ;; *) echo "Unsupported architecture for cloudflared: ${ARCH}" >&2; exit 1 ;; esac \
 && curl -fsSL --retry 3 --retry-delay 2 -o /usr/local/bin/cloudflared "https://github.com/cloudflare/cloudflared/releases/download/2026.11.2/cloudflared-linux-${ARCH}" \
 && chmod 0755 /usr/local/bin/cloudflared \
 && cloudflared --version

COPY bot.py init_admin.py docker-entrypoint.sh ./
COPY app/ ./app/
COPY templates/ ./templates/
COPY static/ ./static/

RUN chmod +x /app/docker-entrypoint.sh \
 && useradd --create-home --no-log-init --shell /usr/sbin/nologin botuser \
 && mkdir -p /var/lib/warp-proxy \
 && chown -R botuser:botuser /var/lib/warp-proxy /home/botuser /app \
 && chmod 0775 /var/lib/warp-proxy

EXPOSE 10000
ENTRYPOINT ["/app/docker-entrypoint.sh"]
CMD ["python", "bot.py"]
