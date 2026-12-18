#!/usr/bin/env bash
# Start WARP in its user-space SOCKS5 proxy mode, then Cloudflare Tunnel and the app.
set -u


WARP_PROXY_PORT="${WARP_PROXY_PORT:-40000}"
WARP_STARTUP_TIMEOUT="${WARP_STARTUP_TIMEOUT:-20}"

if [ "$(id -u)" -eq 0 ] && command -v warp-cli >/dev/null 2>&1 && command -v warp-svc >/dev/null 2>&1; then
  dbus-daemon --system --fork 2>/dev/null || true
  warp-svc >/var/log/warp-svc.log 2>&1 &
  warp_svc_pid=$!
  if [ -S /run/dbus/system_bus_socket ]; then
    # The image runs as an unprivileged user. Permit local WARP control over
    # the container's private system bus without granting NET_ADMIN/TUN access.
    chmod 0666 /run/dbus/system_bus_socket 2>/dev/null || true
  fi

  warp_ready=0
  for _ in $(seq 1 20); do
    if warp-cli --accept-tos registration show >/dev/null 2>&1; then
      warp_ready=1
      break
    fi
    sleep 0.5
  done

  if [ "${warp_ready}" -eq 1 ]; then
    if ! warp-cli --accept-tos registration show 2>/dev/null | grep -qi 'registered'; then
      warp-cli --accept-tos registration new >/dev/null 2>&1 || true
    fi
    warp-cli --accept-tos mode proxy >/dev/null 2>&1 || true
    warp-cli --accept-tos proxy port "${WARP_PROXY_PORT}" >/dev/null 2>&1 || true
    if warp-cli --accept-tos connect >/dev/null 2>&1; then
      proxy_ready=0
      for _ in $(seq 1 "${WARP_STARTUP_TIMEOUT}"); do
        if curl -fsS --max-time 5 --socks5-hostname "127.0.0.1:${WARP_PROXY_PORT}" https://www.cloudflare.com/cdn-cgi/trace >/dev/null 2>&1; then
          proxy_ready=1
          break
        fi
        sleep 1
      done
      if [ "${proxy_ready}" -ne 1 ]; then
        echo "[WARP] SOCKS5 probe failed, retrying with MASQUE over port 443."
        warp-cli --accept-tos tunnel protocol set MASQUE >/dev/null 2>&1 || true
        warp-cli --accept-tos disconnect >/dev/null 2>&1 || true
        warp-cli --accept-tos connect >/dev/null 2>&1 || true
      fi
    fi
  else
    echo "[WARP] warp-svc did not become available; continuing startup."
  fi
else
  echo "[WARP] warp-cli/warp-svc unavailable; continuing startup."
fi

if [ -n "${TUNNEL_TOKEN:-}" ] && command -v cloudflared >/dev/null 2>&1; then
  # Keep tunnel connections independent of the local WARP proxy.
  cloudflared tunnel --no-autoupdate --metrics 0.0.0.0:8080 run --token "${TUNNEL_TOKEN}" &
fi

if [ "$(id -u)" -eq 0 ] && id botuser >/dev/null 2>&1; then
  exec runuser -u botuser -- "$@"
fi

exec "$@"
