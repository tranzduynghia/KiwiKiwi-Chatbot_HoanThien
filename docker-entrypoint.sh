#!/usr/bin/env bash
# WARP is initialized by the app in a bounded background task so a blocked
# WireGuard handshake cannot prevent the web server from binding its port.
set -u

WARP_STATE_DIR="${WARP_STATE_DIR:-/var/lib/warp-proxy}"
mkdir -p "${WARP_STATE_DIR}"
chmod 0700 "${WARP_STATE_DIR}" 2>/dev/null || true
if [ "$(id -u)" -eq 0 ] && id botuser >/dev/null 2>&1; then
  chown -R botuser:botuser "${WARP_STATE_DIR}"
fi

if [ -n "${TUNNEL_TOKEN:-}" ] && command -v cloudflared >/dev/null 2>&1; then
  cloudflared tunnel --no-autoupdate --metrics 0.0.0.0:8080 run --token "${TUNNEL_TOKEN}" &
fi

cd /app || cd "$(dirname "$0")" || exit 1

if [ "$(id -u)" -eq 0 ] && id botuser >/dev/null 2>&1; then
  exec runuser -u botuser -- "$@"
fi
exec "$@"
