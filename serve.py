#!/usr/bin/env python3
"""Local mirror service for https://pi.dev/install.sh.

Serves, out of ./mirror:

    /install.sh                                   the offline installer
    /api/installer/releases/latest                pi release metadata
    /api/installer/releases/<v>/package.json      managed installer manifest
    /api/installer/releases/<v>/package-lock.json managed installer lockfile
    /nodejs/dist/latest-v22.x/<file>              Node.js tarballs + checksums
    /npm/<registry path>                          npm tarballs
    /sync-status                                  last/next sync, as JSON

`@@PI_MIRROR_BASE@@` placeholders inside install.sh and the JSON files are
rewritten on the fly with the base URL of the incoming request, so the mirror
also works when it is reached through another hostname or port.

In service mode (the default) the process also re-syncs the mirror from the
upstream sources (pi.dev, nodejs.org, registry.npmjs.org) every day at 01:00
local time. Files are replaced atomically and the `latest` pointer is published
last, so installs keep working while a sync is in progress.

Usage:
    python3 serve.py                            # http://127.0.0.1:8931, daily 01:00 sync
    python3 serve.py --host 0.0.0.0 --port 8931
    python3 serve.py --sync-at 03:30            # sync at 03:30 instead
    python3 serve.py --no-sync                  # serve only, never sync
    python3 serve.py --sync-now                 # also sync once at startup
    python3 serve.py --public-base http://mirror.lan:8931
"""

from __future__ import annotations

import argparse
import datetime
import functools
import json
import os
import posixpath
import socket
import sys
import threading
import traceback
import urllib.parse
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import mirror_sync  # noqa: E402

MIRROR = mirror_sync.MIRROR
INSTALL_SH = os.path.join(HERE, "install.sh")

PLACEHOLDER = "@@PI_MIRROR_BASE@@"

CONTENT_TYPES = {
    ".sh": "text/x-shellscript; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".tgz": "application/octet-stream",
    ".tar": "application/x-tar",
    ".xz": "application/x-xz",
    ".gz": "application/gzip",
    ".zip": "application/zip",
}

SYNC_RETRIES = 3
SYNC_RETRY_DELAY = 15 * 60  # seconds between failed attempts


def stamp() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def log(message: str) -> None:
    print(f"{stamp()} {message}", flush=True)


def detect_local_ip() -> str | None:
    """Best effort: the address other machines should use to reach us."""
    # 1) let the routing table pick the outgoing interface; no packet is sent
    #    (TEST-NET-1 address, connect() on UDP only resolves the route).
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("192.0.2.1", 9))
            ip = sock.getsockname()[0]
        if ip and not ip.startswith(("127.", "0.")):
            return ip
    except OSError:
        pass

    # 2) hostname resolution
    try:
        ip = socket.gethostbyname(socket.gethostname())
        if not ip.startswith(("127.", "0.")):
            return ip
    except OSError:
        pass

    # 3) any non-loopback address the hostname resolves to
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith(("127.", "0.")):
                return ip
    except OSError:
        pass

    return None


WILDCARD_HOSTS = ("", "0.0.0.0", "::", "[::]")


def is_wildcard_host(host: str) -> bool:
    return host.strip() in WILDCARD_HOSTS


# --------------------------------------------------------------------- syncing


def parse_hhmm(value: str) -> tuple[int, int]:
    try:
        hour_text, minute_text = value.split(":", 1)
        hour, minute = int(hour_text), int(minute_text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid time {value!r}, expected HH:MM")
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise argparse.ArgumentTypeError(f"invalid time {value!r}, expected HH:MM")
    return hour, minute


def next_run_at(hour: int, minute: int, reference: datetime.datetime | None = None) -> datetime.datetime:
    now = reference or datetime.datetime.now()
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += datetime.timedelta(days=1)
    return target


class SyncScheduler(threading.Thread):
    """Runs a full mirror sync once a day at a fixed local time."""

    daemon = True

    def __init__(self, at: tuple[int, int], run_now: bool = False, **sync_kwargs) -> None:
        super().__init__(name="pi-mirror-sync")
        self.at = at
        self.run_now = run_now
        self.sync_kwargs = sync_kwargs
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.next_run: datetime.datetime | None = None
        self.last_error: str | None = None

    # -- scheduling ------------------------------------------------------

    def stop(self) -> None:
        self.stop_event.set()

    def _sleep_until(self, when: datetime.datetime) -> bool:
        """Sleep until `when`; return True if the scheduler was stopped."""
        while not self.stop_event.is_set():
            remaining = (when - datetime.datetime.now()).total_seconds()
            if remaining <= 0:
                return False
            self.stop_event.wait(min(remaining, 30))
        return True

    def run(self) -> None:
        if self.run_now:
            log("[sync] startup sync requested (--sync-now)")
            self.run_sync_with_retries()

        while not self.stop_event.is_set():
            self.next_run = next_run_at(*self.at)
            log(
                "[sync] next scheduled sync: "
                + self.next_run.strftime("%Y-%m-%d %H:%M")
                + " local time"
            )
            if self._sleep_until(self.next_run):
                return
            log("[sync] daily sync triggered")
            self.run_sync_with_retries()
            self.next_run = None

    # -- the actual sync -------------------------------------------------

    def run_sync_with_retries(self) -> None:
        for attempt in range(1, SYNC_RETRIES + 1):
            if self.run_sync():
                return
            if attempt < SYNC_RETRIES:
                log(f"[sync] retrying in {SYNC_RETRY_DELAY // 60} minutes ({attempt}/{SYNC_RETRIES})")
                if self._sleep_until(datetime.datetime.now() + datetime.timedelta(seconds=SYNC_RETRY_DELAY)):
                    return

    def run_sync(self) -> bool:
        if not self.lock.acquire(blocking=False):
            log("[sync] another sync is already running, skipping")
            return False
        started = mirror_sync.now_iso()
        try:
            mirror_sync.sync(log=log, **self.sync_kwargs)
            self.last_error = None
            return True
        except mirror_sync.MirrorError as error:
            self.last_error = str(error)
            mirror_sync.record_failure(self.last_error, started)
            log(f"[sync] FAILED: {error} (the mirror keeps serving the previous version)")
            return False
        except Exception as error:  # noqa: BLE001 - never let the scheduler die
            self.last_error = f"{type(error).__name__}: {error}"
            mirror_sync.record_failure(self.last_error, started)
            log("[sync] FAILED with unexpected error:")
            traceback.print_exc()
            return False
        finally:
            self.lock.release()

    # -- introspection ---------------------------------------------------

    def info(self) -> dict:
        status = mirror_sync.read_status()
        return {
            "mode": "service",
            "scheduleEnabled": True,
            "scheduleAt": "%02d:%02d" % self.at,
            "nextRun": self.next_run.isoformat(timespec="seconds") if self.next_run else None,
            "lastError": self.last_error,
            **status,
        }


# --------------------------------------------------------------------- serving


def read_manifest() -> dict:
    try:
        with open(os.path.join(MIRROR, "MANIFEST.json"), "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return {}


def build_index(base: str, scheduler: "SyncScheduler | None") -> str:
    manifest = read_manifest()
    pi_version = manifest.get("pi", {}).get("version", "?")
    node_version = manifest.get("node", {}).get("version", "?")

    package_count = 0
    if pi_version != "?":
        lock_path = os.path.join(MIRROR, "api", "installer", "releases", pi_version, "package-lock.json")
        try:
            with open(lock_path, "r", encoding="utf-8") as handle:
                package_count = sum(1 for name in json.load(handle)["packages"] if name)
        except (OSError, ValueError, KeyError):
            package_count = 0

    if scheduler is None:
        sync_block = "disabled (--no-sync)\n"
    else:
        info = scheduler.info()
        lines = []
        lines.append(f"    schedule      daily at {info['scheduleAt']} local time")
        lines.append(f"    next run      {info['nextRun'] or '(computing)'}")
        lines.append(f"    last attempt  {info.get('lastAttempt') or 'never'}")
        lines.append(f"    last success  {info.get('lastSuccess') or 'never'}")
        if info.get("ok") is False:
            lines.append(f"    state         FAILED: {info.get('error') or info.get('lastError')}")
        elif info.get("ok"):
            lines.append("    state         ok")
        else:
            lines.append("    state         not run yet")
        sync_block = "\n".join(lines) + "\n"

    return (
        "pi offline mirror\n"
        "=================\n"
        "\n"
        "install pi on this machine:\n"
        "\n"
        f"    curl -fsSL {base}/install.sh | sh\n"
        "\n"
        "or, without a pipe:\n"
        "\n"
        f"    curl -fsSLO {base}/install.sh && sh install.sh\n"
        "\n"
        "mirrored content:\n"
        f"    pi        {pi_version}\n"
        f"    node      v{node_version}\n"
        f"    packages  {package_count} npm tarballs\n"
        "\n"
        "sync from upstream (pi.dev, nodejs.org, registry.npmjs.org):\n"
        f"{sync_block}"
        "\n"
        f"everything is served from {base}/\n"
        f"machine readable sync state: {base}/sync-status\n"
    )


class MirrorHandler(SimpleHTTPRequestHandler):
    public_base: str | None = None
    scheduler: "SyncScheduler | None" = None

    server_version = "pi-offline-mirror/1.1"

    # -- helpers ---------------------------------------------------------

    def base_url(self) -> str:
        if self.public_base:
            return self.public_base
        host = self.headers.get("Host") or ""
        if is_wildcard_host(host.split(":")[0]):
            # the client dialled the wildcard address; advertise a usable one
            host = f"{detect_local_ip() or '127.0.0.1'}:{self.server.server_address[1]}"
        if not host:
            host = f"127.0.0.1:{self.server.server_address[1]}"
        return f"http://{host}"

    def translate_path(self, path: str) -> str:
        path = urllib.parse.urlsplit(path).path
        path = urllib.parse.unquote(path)
        path = posixpath.normpath(path)
        parts = [part for part in path.split("/") if part not in ("", ".", "..")]
        return os.path.join(MIRROR, *parts)

    def send_bytes(self, body: bytes, content_type: str, cache: bool = True) -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if cache:
            self.send_header("Cache-Control", "public, max-age=3600")
        else:
            self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_file(self, path: str, cache: bool = True) -> None:
        extension = os.path.splitext(path)[1].lower()
        content_type = CONTENT_TYPES.get(extension, "application/octet-stream")
        with open(path, "rb") as handle:
            self.send_bytes(handle.read(), content_type, cache=cache)

    def send_text(self, text: str, content_type: str = "text/plain; charset=utf-8") -> None:
        self.send_bytes(text.encode("utf-8"), content_type, cache=False)

    def send_404(self, reason: str) -> None:
        self.send_error(404, reason, explain=f"{reason}\n\nRun `python3 mirror_sync.py` to populate the mirror.")

    def send_error(self, code, message=None, explain=None):
        if code == 404 and explain:
            body = explain.encode("utf-8")
            self.send_response(404)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
            return
        super().send_error(code, message, explain)

    def substitution_needed(self, path: str) -> bool:
        return path.endswith((".json", ".sh"))

    def serve_with_base(self, path: str) -> None:
        with open(path, "r", encoding="utf-8") as handle:
            text = handle.read()
        text = text.replace(PLACEHOLDER, self.base_url())
        content_type = CONTENT_TYPES.get(os.path.splitext(path)[1].lower(), "text/plain; charset=utf-8")
        self.send_text(text, content_type)

    # -- request handling ------------------------------------------------

    def do_GET(self) -> None:
        route = urllib.parse.urlsplit(self.path).path
        route = posixpath.normpath(urllib.parse.unquote(route))

        if route in ("/", "/index.html"):
            self.send_text(build_index(self.base_url(), self.scheduler))
            return

        if route in ("/sync-status", "/sync-status.json"):
            self.serve_sync_status()
            return

        if route in ("/install.sh", "/install"):
            if not os.path.exists(INSTALL_SH):
                self.send_404("install.sh is missing")
                return
            self.serve_with_base(INSTALL_SH)
            return

        target = self.translate_path(self.path)
        if not os.path.isfile(target):
            self.send_404(f"not mirrored: {route}")
            return

        if self.substitution_needed(target):
            self.serve_with_base(target)
        else:
            self.send_file(target)

    do_HEAD = do_GET

    def serve_sync_status(self) -> None:
        if self.scheduler is None:
            payload = {"mode": "serve-only", "scheduleEnabled": False, **mirror_sync.read_status()}
        else:
            payload = self.scheduler.info()
        self.send_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", "application/json; charset=utf-8")

    # -- logging ---------------------------------------------------------

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write(f"{stamp()} {self.address_string()} {fmt % args}\n")

    @staticmethod
    def summary() -> dict:
        manifest = read_manifest()
        return {
            "pi_version": manifest.get("pi", {}).get("version", "?"),
            "node_version": manifest.get("node", {}).get("version", "?"),
        }


def make_server(host: str, port: int, public_base: str | None, scheduler: "SyncScheduler | None") -> ThreadingHTTPServer:
    MirrorHandler.public_base = public_base
    MirrorHandler.scheduler = scheduler

    class Server(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True

    return Server((host, port), MirrorHandler)


def main() -> int:
    parser = argparse.ArgumentParser(description="Serve the offline pi installer mirror.")
    parser.add_argument("--host", default="127.0.0.1", help="bind address (default: %(default)s)")
    parser.add_argument("--port", type=int, default=8931, help="port (default: %(default)s)")
    parser.add_argument(
        "--public-base",
        default=None,
        help="base URL handed to clients, e.g. http://mirror.lan:8931 (default: from the request Host header)",
    )
    parser.add_argument(
        "--sync-at",
        type=parse_hhmm,
        default=parse_hhmm("01:00"),
        metavar="HH:MM",
        help="local time of the daily upstream sync (default: %(default)s)",
    )
    parser.add_argument("--no-sync", action="store_true", help="never sync from upstream, only serve")
    parser.add_argument("--sync-now", action="store_true", help="run one sync immediately on startup")
    parser.add_argument(
        "--node-platforms",
        default=" ".join(mirror_sync.DEFAULT_NODE_PLATFORMS),
        help="space separated Node.js builds to mirror (default: %(default)s)",
    )
    parser.add_argument(
        "--keep-releases",
        type=int,
        default=mirror_sync.DEFAULT_KEEP_RELEASES,
        help="number of pi releases to keep after a sync, 0 disables pruning (default: %(default)s)",
    )
    args = parser.parse_args()

    for required in (INSTALL_SH, os.path.join(MIRROR, "api", "installer", "releases", "latest")):
        if not os.path.exists(required):
            print(f"error: {required} is missing; run `python3 mirror_sync.py` first", file=sys.stderr)
            return 1

    scheduler = None
    if not args.no_sync:
        scheduler = SyncScheduler(
            args.sync_at,
            run_now=args.sync_now,
            node_platforms=args.node_platforms.split(),
            keep_releases=args.keep_releases,
        )

    server = make_server(
        args.host,
        args.port,
        args.public_base.rstrip("/") if args.public_base else None,
        scheduler,
    )
    base = MirrorHandler.public_base or f"http://{args.host}:{server.server_address[1]}"
    wildcard_bind = is_wildcard_host(args.host)
    local_ip = None
    if wildcard_bind and not MirrorHandler.public_base:
        local_ip = detect_local_ip()
        base = f"http://{local_ip or '127.0.0.1'}:{server.server_address[1]}"

    log(f"pi offline mirror listening on {args.host}:{server.server_address[1]}")
    log(f"  install with:  curl -fsSL {base}/install.sh | sh")
    if wildcard_bind and not MirrorHandler.public_base:
        if local_ip:
            log(f"  local only:    curl -fsSL http://127.0.0.1:{server.server_address[1]}/install.sh | sh")
        else:
            log("  (no non-loopback address found; replace 127.0.0.1 with this host's IP)")
    if scheduler is None:
        log("  upstream sync: disabled (--no-sync)")
    else:
        log(f"  upstream sync: daily at {args.sync_at[0]:02d}:{args.sync_at[1]:02d} local time")
        scheduler.start()
    log("  Ctrl-C to stop")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log("stopping")
    finally:
        if scheduler is not None:
            scheduler.stop()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())