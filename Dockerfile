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

ARG TARGETARCH
ARG WGCF_VERSION=2.3.1
ARG WGCF_SHA256_AMD64=4fb7a136aa470ece11d17949c7db07b040ec9c604742dc8680bcf1889f85d0c8
ARG WGCF_SHA256_ARM64=710ab2d8ac145d81a4cf0c11bdb0e05914f77ae2a45f67b87e718d84b4cb7301
ARG WIREPROXY_VERSION=1.1.3
ARG WIREPROXY_SHA256_AMD64=e88c1d090740373fc606c1bafd81d9a5eadc642cce5667616e20e9d7a444f51c
ARG WIREPROXY_SHA256_ARM64=370e00bd2167960d1ecd1c3c1439715bbaa94a0a110a2040468670c9af6021b6
RUN set -eux \
 && apt-get update \
 && apt-get install -y --no-install-recommends curl ca-certificates \
 && ARCH="${TARGETARCH:-$(dpkg --print-architecture)}" \
 && case "${ARCH}" in \
      amd64|x86_64) ARCH=amd64; WGCF_SHA256="${WGCF_SHA256_AMD64}"; WIREPROXY_SHA256="${WIREPROXY_SHA256_AMD64}" ;; \
      arm64|aarch64) ARCH=arm64; WGCF_SHA256="${WGCF_SHA256_ARM64}"; WIREPROXY_SHA256="${WIREPROXY_SHA256_ARM64}" ;; \
      *) echo "Unsupported architecture for wgcf/wireproxy: ${ARCH}" >&2; exit 1 ;; \
    esac \
 && curl -fsSL --retry 3 --retry-delay 2 -o /tmp/wgcf \
      "https://github.com/ViRb3/wgcf/releases/download/v${WGCF_VERSION}/wgcf_${WGCF_VERSION}_linux_${ARCH}" \
 && echo "${WGCF_SHA256}  /tmp/wgcf" | sha256sum -c - \
 && mv /tmp/wgcf /usr/local/bin/wgcf \
 && curl -fsSL --retry 3 --retry-delay 2 -o /tmp/wireproxy.tar.gz \
      "https://github.com/whyvl/wireproxy/releases/download/v${WIREPROXY_VERSION}/wireproxy_linux_${ARCH}.tar.gz" \
 && echo "${WIREPROXY_SHA256}  /tmp/wireproxy.tar.gz" | sha256sum -c - \
 && tar -xz -C /usr/local/bin -f /tmp/wireproxy.tar.gz wireproxy \
 && rm -f /tmp/wireproxy.tar.gz \
 && chmod 0755 /usr/local/bin/wgcf /usr/local/bin/wireproxy \
 && apt-get purge -y --auto-remove curl \
 && rm -rf /var/lib/apt/lists/*

RUN wgcf --help >/dev/null && wireproxy --version

COPY --from=cloudflare/cloudflared:2026.11.2 /usr/local/bin/cloudflared /usr/local/bin/cloudflared

COPY bot.py init_admin.py docker-entrypoint.sh ./
COPY app/ ./app/
COPY templates/ ./templates/
COPY static/ ./static/

RUN chmod +x /app/docker-entrypoint.sh \
 && useradd --create-home --no-log-init --shell /usr/sbin/nologin botuser \
 && mkdir -p /var/lib/warp-proxy \
 && chown -R botuser:botuser /var/lib/warp-proxy /home/botuser /app \
 && chmod 0775 /var/lib/warp-proxy

USER botuser

EXPOSE 10000
ENTRYPOINT ["/app/docker-entrypoint.sh"]
CMD ["python", "bot.py"]
