#!/usr/bin/env bash
# Bootstrap user-space WARP using wgcf and a loopback-only wireproxy listener.
set -u

WARP_PROXY_PORT="${WARP_PROXY_PORT:-40000}"
WARP_STATE_DIR="${WARP_STATE_DIR:-/var/lib/warp-proxy}"
mkdir -p "${WARP_STATE_DIR}"
chmod 0700 "${WARP_STATE_DIR}" 2>/dev/null || true

if [ -x /usr/local/bin/wgcf ] && [ -x /usr/local/bin/wireproxy ]; then
  cd "${WARP_STATE_DIR}" || true
  if [ ! -s wgcf-account.toml ]; then
    /usr/local/bin/wgcf register --accept-tos >/dev/null 2>&1 || echo "[WARP] wgcf registration failed; continuing app startup."
  fi
  if [ -s wgcf-account.toml ] && [ ! -s wgcf-profile.conf ]; then
    /usr/local/bin/wgcf generate >/dev/null 2>&1 || echo "[WARP] wgcf profile generation failed; continuing app startup."
  fi
  if [ -s wgcf-profile.conf ] && [ ! -e "${WARP_STATE_DIR}/wireproxy.conf" ]; then
    /usr/local/bin/python3 -I -S - "${WARP_STATE_DIR}/wgcf-profile.conf" "${WARP_STATE_DIR}/wireproxy.conf" "${WARP_PROXY_PORT}" <<'PY'
import configparser, os, sys
source, destination, port = sys.argv[1], sys.argv[2], int(sys.argv[3])
config = configparser.ConfigParser(interpolation=None)
config.optionxform = str
config.read(source)
interface, peer = config["Interface"], config["Peer"]
required = ((interface, "PrivateKey"), (interface, "Address"), (peer, "PublicKey"), (peer, "Endpoint"))
if any(not section.get(key) for section, key in required):
    raise SystemExit("invalid wgcf profile")
lines = ["[Interface]"]
lines += [f"{key} = {interface[key]}" for key in ("PrivateKey", "Address", "DNS") if interface.get(key)]
lines += ["MTU = 1280", "", "[Peer]"]
lines += [f"{key} = {peer[key]}" for key in ("PublicKey", "AllowedIPs", "Endpoint", "PersistentKeepalive") if peer.get(key)]
lines += ["", "[Socks5]", f"BindAddress = 127.0.0.1:{port}", ""]
tmp = destination + ".tmp"
fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as output:
    output.write("\n".join(lines))
os.replace(tmp, destination)
PY
  fi
  if [ "$(id -u)" -eq 0 ] && id botuser >/dev/null 2>&1; then
    chown -R botuser:botuser "${WARP_STATE_DIR}"
  fi
  if [ -s "${WARP_STATE_DIR}/wireproxy.conf" ]; then
    /usr/local/bin/wireproxy -c "${WARP_STATE_DIR}/wireproxy.conf" >/dev/null 2>&1 &
    echo "[WARP] wireproxy started for 127.0.0.1:${WARP_PROXY_PORT}."
  fi
else
  echo "[WARP] wgcf/wireproxy binaries unavailable; continuing app startup."
fi

if [ -n "${TUNNEL_TOKEN:-}" ] && command -v cloudflared >/dev/null 2>&1; then
  cloudflared tunnel --no-autoupdate --metrics 0.0.0.0:8080 run --token "${TUNNEL_TOKEN}" &
fi

cd /app || cd "$(dirname "$0")" || exit 1

if [ "$(id -u)" -eq 0 ] && id botuser >/dev/null 2>&1; then
  exec runuser -u botuser -- "$@"
fi
exec "$@"
