#!/usr/bin/env bash
# Non-blocking container entrypoint:
# - Ensures the WARP state directory (/var/lib/warp-proxy) exists and is writable
# - Registers a free Cloudflare WARP account with static `wgcf` (optional WARP+ via WGCF_LICENSE_KEY) and generates a WireGuard profile
# - Renders wireproxy.conf with a SOCKS5 listener strictly bound to 127.0.0.1:<WARP_PROXY_PORT> (never 0.0.0.0)
# - Starts `wireproxy` (user-space WireGuard, no root / TUN / DBus / systemd) in the background with a bounded readiness check
# - Never prints secret values (WARP_LICENSE_KEY, WireGuard private keys) to stdout/stderr

set -u

WARP_ENABLED_RAW="${WARP_ENABLED:-true}"
WARP_PROXY_PORT_RAW="${WARP_PROXY_PORT:-40000}"
WARP_HTTP_PROXY_PORT_RAW="${WARP_HTTP_PROXY_PORT:-}"
WARP_STARTUP_TIMEOUT_RAW="${WARP_STARTUP_TIMEOUT:-5}"
WARP_STATE_DIR="${WARP_STATE_DIR:-/var/lib/warp-proxy}"
WGCF_TIMEOUT=25

# Validate numeric ports & timeout safely (loopback port 1..65535)
if [[ "${WARP_PROXY_PORT_RAW}" =~ ^[0-9]+$ ]] && [ "${WARP_PROXY_PORT_RAW}" -ge 1 ] && [ "${WARP_PROXY_PORT_RAW}" -le 65535 ]; then
  WARP_PROXY_PORT="${WARP_PROXY_PORT_RAW}"
else
  WARP_PROXY_PORT=40000
fi

WARP_HTTP_PROXY_PORT=""
if [[ "${WARP_HTTP_PROXY_PORT_RAW}" =~ ^[0-9]+$ ]] && [ "${WARP_HTTP_PROXY_PORT_RAW}" -ge 1 ] && [ "${WARP_HTTP_PROXY_PORT_RAW}" -le 65535 ] && [ "${WARP_HTTP_PROXY_PORT_RAW}" != "${WARP_PROXY_PORT}" ]; then
  WARP_HTTP_PROXY_PORT="${WARP_HTTP_PROXY_PORT_RAW}"
fi

if [[ "${WARP_STARTUP_TIMEOUT_RAW}" =~ ^[0-9]+$ ]] && [ "${WARP_STARTUP_TIMEOUT_RAW}" -ge 1 ] && [ "${WARP_STARTUP_TIMEOUT_RAW}" -le 15 ]; then
  WARP_STARTUP_TIMEOUT="${WARP_STARTUP_TIMEOUT_RAW}"
else
  WARP_STARTUP_TIMEOUT=5
fi

is_truthy() {
  case "${1,,}" in
    0|false|no|off|"") return 1 ;;
    *) return 0 ;;
  esac
}

run_clean() ( exec -c "$@" )

probe_proxy_port() {
  run_clean /usr/local/bin/python3 -I -S - "$1" <<'PY' >/dev/null 2>&1
import socket, sys
port = int(sys.argv[1])
with socket.create_connection(("127.0.0.1", port), timeout=0.25):
    pass
PY
}

run_wgcf() (
  cd "${WARP_STATE_DIR}" || return 1
  if [ "$1" = update ]; then
    # Keep the license out of argv and out of the timeout process's environment.
    # Only the execve of wgcf receives it (read from the caller's private pipe).
    exec -c /usr/bin/timeout "${WGCF_TIMEOUT}" /usr/local/bin/python3 -I -S -c '
import os
import sys

license_key = sys.stdin.read()
if not license_key:
    sys.exit(1)
os.execve("/usr/local/bin/wgcf", ["wgcf", "update"], {"WGCF_LICENSE_KEY": license_key})
'
  else
    exec -c /usr/bin/timeout "${WGCF_TIMEOUT}" /usr/local/bin/wgcf "$@" </dev/null
  fi
) >/dev/null 2>&1

render_wireproxy_config() {
  run_clean /usr/local/bin/python3 -I -S - "${WARP_STATE_DIR}/wgcf-profile.conf" "${WARP_STATE_DIR}/wireproxy.conf" "${WARP_PROXY_PORT}" "${WARP_HTTP_PROXY_PORT}" <<'PY'
import configparser, os, sys
src, dst, socks_port, http_port = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4]
cp = configparser.ConfigParser(interpolation=None, strict=False)
cp.optionxform = str
cp.read(src)
iface, peer = cp["Interface"], cp["Peer"]
for key, sec in (("PrivateKey", iface), ("Address", iface), ("PublicKey", peer), ("Endpoint", peer)):
    if not sec.get(key):
        raise SystemExit(f"profile missing {key}")
lines = ["[Interface]"]
lines += [f"{k} = {iface[k]}" for k in ("PrivateKey", "Address", "DNS") if iface.get(k)]
lines.append("MTU = 1280")
lines += ["", "[Peer]"]
lines += [f"{k} = {peer[k]}" for k in ("PublicKey", "AllowedIPs", "Endpoint", "PersistentKeepalive") if peer.get(k)]
lines += ["", "[Socks5]", f"BindAddress = 127.0.0.1:{socks_port}"]
if http_port:
    lines += ["", "[http]", f"BindAddress = 127.0.0.1:{int(http_port)}"]
tmp = dst + ".tmp"
fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as fp:
    fp.write("\n".join(lines) + "\n")
os.replace(tmp, dst)
PY
}

start_warp_proxy() {
  if ! is_truthy "${WARP_ENABLED_RAW}"; then
    echo "[WARP] Disabled via WARP_ENABLED=${WARP_ENABLED_RAW}; booting with direct outbound."
    return 0
  fi

  if [ ! -x /usr/local/bin/wgcf ] || [ ! -x /usr/local/bin/wireproxy ]; then
    echo "[WARP] wgcf/wireproxy not installed; booting with direct outbound."
    return 0
  fi

  if probe_proxy_port "${WARP_PROXY_PORT}"; then
    echo "[WARP] 127.0.0.1:${WARP_PROXY_PORT} already listening; skipping wireproxy bootstrap."
    return 0
  fi

  run_clean /usr/bin/mkdir -p -- "${WARP_STATE_DIR}" 2>/dev/null || true
  if [ ! -w "${WARP_STATE_DIR}" ]; then
    echo "[WARP] State dir not writable; booting with direct outbound (Python WARP manager will retry)."
    return 0
  fi
  umask 077

  local regenerate=0
  if [ ! -s "${WARP_STATE_DIR}/wgcf-account.toml" ]; then
    if ! run_wgcf register --accept-tos; then
      echo "[WARP] wgcf register failed; booting with direct outbound."
      return 0
    fi
    regenerate=1
  fi

  local license_key="${WARP_LICENSE_KEY:-${WGCF_LICENSE_KEY:-}}"
  if [ -n "${license_key}" ]; then
    local digest applied=""
    digest="$(printf '%s' "${license_key}" | run_clean /usr/bin/sha256sum)"
    digest="${digest%% *}"
    if [ -r "${WARP_STATE_DIR}/.license-applied" ]; then
      IFS= read -r applied < "${WARP_STATE_DIR}/.license-applied" || true
    fi
    if [ -n "${digest}" ] && [ "${applied}" != "${digest}" ]; then
      if printf '%s' "${license_key}" | run_wgcf update; then
        printf '%s' "${digest}" > "${WARP_STATE_DIR}/.license-applied"
        regenerate=1
      else
        echo "[WARP] WARP+ license not applied; continuing with free profile."
      fi
    fi
  fi
  unset license_key

  if [ "${regenerate}" -eq 1 ] || [ ! -s "${WARP_STATE_DIR}/wgcf-profile.conf" ]; then
    if ! run_wgcf generate; then
      echo "[WARP] wgcf generate failed; booting with direct outbound."
      return 0
    fi
  fi

  if ! render_wireproxy_config >/dev/null 2>&1; then
    echo "[WARP] Could not render wireproxy.conf from WireGuard profile; booting with direct outbound."
    return 0
  fi

  local log_file="${WARP_STATE_DIR}/wireproxy.log"
  : >"${log_file}"
  # Do not persist raw diagnostics from a process that reads the private profile.
  ( exec -c /usr/local/bin/wireproxy -c "${WARP_STATE_DIR}/wireproxy.conf" ) >/dev/null 2>&1 </dev/null &
  local wp_pid=$!

  local deadline=$(( $(run_clean /usr/bin/date +%s) + WARP_STARTUP_TIMEOUT ))
  while [ "$(run_clean /usr/bin/date +%s)" -le "${deadline}" ]; do
    if ! kill -0 "${wp_pid}" >/dev/null 2>&1; then
      printf '%s\n' 'wireproxy exited early during bootstrap' >"${log_file}"
      echo "[WARP] wireproxy exited early; booting with direct outbound."
      return 0
    fi
    if probe_proxy_port "${WARP_PROXY_PORT}"; then
      echo "[WARP] wireproxy SOCKS5 ready at 127.0.0.1:${WARP_PROXY_PORT} (pid=${wp_pid})."
      return 0
    fi
    run_clean /usr/bin/sleep 0.5
  done

  echo "[WARP] 127.0.0.1:${WARP_PROXY_PORT} still warming up after ${WARP_STARTUP_TIMEOUT}s; continuing boot (Python will auto-detect or fall back to direct)."
  return 0
}

( set +x; start_warp_proxy ) || true

exec "$@"
