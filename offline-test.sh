#!/bin/sh
# End-to-end offline check.
#
# Runs the mirror service and the installer inside a network namespace that
# only has loopback, so any attempt to reach the internet fails. A fresh HOME
# is used, so the real pi installation on this machine is left alone.
#
#   ./offline-test.sh
set -eu

cd "$(dirname "$0")"

if ! command -v unshare >/dev/null 2>&1; then
  echo "unshare not available; skipping the network-isolated test" >&2
  exit 0
fi

exec unshare -rn sh -c '
  set -eu
  ip link set lo up

  PORT=8932
  unset PI_MANAGED_INSTALL_ROOT PI_CODING_AGENT_DIR PI_NPM_INSTALL_PREFIX PI_NPM_UNINSTALL_PREFIX PI_LEGACY_INSTALL 2>/dev/null || true
  HOME=/tmp/pi-offline-test-home
  export HOME
  # keep the real pi install (~/.pi/agent/bin) off PATH so this is a fresh install
  PATH=/usr/local/bin:/usr/bin:/bin
  export PATH
  rm -rf "$HOME"
  mkdir -p "$HOME"

  echo "HOME=$HOME"

  echo "--- internet reachability inside the namespace (expected to fail) ---"
  if curl -fsS --max-time 5 https://pi.dev/install.sh >/dev/null 2>&1; then
    echo "FAIL: the namespace still has internet access"
    exit 1
  fi
  echo "ok: no internet access"

  python3 serve.py --port "$PORT" --no-sync >/tmp/pi-offline-serve.log 2>&1 &
  serve_pid=$!
  trap "kill $serve_pid 2>/dev/null || true" EXIT

  i=0
  while [ "$i" -lt 50 ]; do
    curl -fsS "http://127.0.0.1:$PORT/" >/dev/null 2>&1 && break
    i=$((i + 1))
    sleep 0.2
  done

  echo "--- running the mirrored installer ---"
  curl -fsS "http://127.0.0.1:$PORT/install.sh" | sh

  echo "--- verifying the install ---"
  PI_BIN=""
  for candidate in "$HOME/.pi/agent/bin/pi" "$HOME/.local/bin/pi" "$HOME/.pi/agent/install/bin/pi"; do
    [ -x "$candidate" ] && PI_BIN=$candidate && break
  done
  if [ -z "$PI_BIN" ]; then
    echo "FAIL: no pi executable was installed under $HOME"
    find "$HOME" -maxdepth 6 -name pi | head
    exit 1
  fi
  case "$PI_BIN" in
    "$HOME"/*) ;;
    *)
      echo "FAIL: pi was installed outside the test HOME: $PI_BIN"
      exit 1
      ;;
  esac
  echo "pi binary: $PI_BIN"
  "$PI_BIN" --version

  echo "--- checking that the client stayed inside the mirror ---"
  if grep -q "registry.npmjs.org" /tmp/pi-offline-serve.log; then
    echo "FAIL: the client asked for something outside the mirror"
    exit 1
  fi
  echo "ok: every request was served by the mirror"
  echo "OFFLINE INSTALL TEST PASSED"
'