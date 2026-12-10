#!/usr/bin/env python3
"""Mirror everything that https://pi.dev/install.sh needs.

The result is a self-contained `mirror/` tree:

    mirror/nodejs/dist/latest-v22.x/SHASUMS256.txt
    mirror/nodejs/dist/latest-v22.x/node-vX.Y.Z-<platform>-<arch>.tar.xz
    mirror/api/installer/releases/latest
    mirror/api/installer/releases/<version>/package.json
    mirror/api/installer/releases/<version>/package-lock.json
    mirror/npm/<npm tarball paths>

Absolute URLs inside the JSON artefacts are rewritten to the placeholder
`@@PI_MIRROR_BASE@@`, which serve.py substitutes with the base URL of the
incoming request (so the mirror also works from another machine).

`sync()` is the reusable entry point; serve.py calls it once a day when it runs
in service mode. Run this file directly for a one-off manual sync:

    python3 mirror_sync.py                # sync now
    python3 mirror_sync.py --force        # re-download every file
    python3 mirror_sync.py --node-platforms "linux-x64 linux-arm64"
"""

from __future__ import annotations

import argparse
import base64
import datetime
import hashlib
import json
import os
import shutil
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
MIRROR = os.path.join(HERE, "mirror")

PLACEHOLDER = "@@PI_MIRROR_BASE@@"

PI_PACKAGE = "@earendil-works/pi-coding-agent"
PI_INSTALLER_API = "https://pi.dev/api/installer/releases"
NODE_DIST = "https://nodejs.org/dist/latest-v22.x"
NODE_DIST_ALIAS = "latest-v22.x"
NPM_REGISTRY = "https://registry.npmjs.org/"
NPM_REGISTRY_PREFIX = NPM_REGISTRY

DEFAULT_NODE_PLATFORMS = ["linux-x64", "linux-arm64", "darwin-x64", "darwin-arm64"]
DEFAULT_KEEP_RELEASES = 3

USER_AGENT = "pi-offline-mirror/1.1"

STATUS_PATH = os.path.join(MIRROR, "SYNC_STATUS.json")


class MirrorError(RuntimeError):
    """A sync step failed (network, checksum, upstream format change...)."""


# ---------------------------------------------------------------- small utils


def now_iso() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def human(n: int) -> str:
    size = float(n)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if size < 1024 or unit == "GiB":
            return f"{size:.0f}{unit}" if unit == "B" else f"{size:.1f}{unit}"
        size /= 1024
    return f"{n}B"


def download(url: str, dest: str, retries: int = 4, log=print) -> int:
    """Download `url` to `dest` atomically. Returns the byte count."""
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    tmp = dest + ".part"
    last_error: Exception | None = None

    for attempt in range(1, retries + 1):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(request, timeout=120) as response:
                expected = response.headers.get("Content-Length")
                with open(tmp, "wb") as handle:
                    shutil.copyfileobj(response, handle, 1 << 20)
            size = os.path.getsize(tmp)
            if expected is not None and int(expected) != size:
                raise IOError(f"short read: got {size}, expected {expected} bytes")
            os.replace(tmp, dest)
            return size
        except (urllib.error.URLError, IOError, OSError) as error:
            last_error = error
            if os.path.exists(tmp):
                os.remove(tmp)
            if attempt < retries:
                delay = 2 ** (attempt - 1)
                log(f"    ! {url}: {error} (retry {attempt}/{retries - 1} in {delay}s)")
                time.sleep(delay)

    raise MirrorError(f"failed to download {url}: {last_error}")


def read_json(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def write_json(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, ensure_ascii=False)
        handle.write("\n")
    os.replace(tmp, path)


def sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_integrity(path: str, integrity: str) -> bool:
    """Verify an SRI string such as `sha512-<base64>` against a file."""
    if not integrity:
        return True
    algorithm, _, encoded = integrity.partition("-")
    if algorithm not in ("sha1", "sha256", "sha384", "sha512"):
        return True
    digest = hashlib.new(algorithm)
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return base64.b64encode(digest.digest()).decode() == encoded.strip()


def version_key(version: str) -> tuple:
    core = version.split("-")[0].split("+")[0]
    parts = []
    for piece in core.split("."):
        parts.append(int(piece) if piece.isdigit() else 0)
    return tuple(parts)


# ------------------------------------------------------------------- mirroring


def mirror_installer_release(force: bool, log) -> dict:
    """Mirror the pi installer release metadata, manifest and lockfile.

    `latest` is written last so clients never see a version whose artefacts are
    still missing.
    """
    api_dir = os.path.join(MIRROR, "api", "installer", "releases")
    latest_path = os.path.join(api_dir, "latest")
    incoming_path = latest_path + ".incoming"

    log("==> pi installer release metadata")
    download(f"{PI_INSTALLER_API}/latest", incoming_path, log=log)
    metadata = read_json(incoming_path)
    version = metadata.get("version")
    if not version:
        raise MirrorError("release metadata has no version")

    for package in metadata.get("packages", []):
        tarball = package.get("tarball", "")
        if tarball.startswith(NPM_REGISTRY_PREFIX):
            package["tarball"] = PLACEHOLDER + "/npm/" + tarball[len(NPM_REGISTRY_PREFIX):]
    write_json(incoming_path, metadata)

    release_dir = os.path.join(api_dir, version)
    manifest_path = os.path.join(release_dir, "package.json")
    lock_path = os.path.join(release_dir, "package-lock.json")

    log(f"==> pi {version}: package.json + package-lock.json")
    if force or not os.path.exists(manifest_path):
        download(f"{PI_INSTALLER_API}/{version}/package.json", manifest_path, log=log)
    if force or not os.path.exists(lock_path):
        download(f"{PI_INSTALLER_API}/{version}/package-lock.json", lock_path, log=log)

    lock = read_json(lock_path)
    setup = read_json(manifest_path)
    if lock.get("lockfileVersion") != 3:
        raise MirrorError("unexpected lockfileVersion, the installer expects 3")
    if setup.get("version") != version:
        raise MirrorError("installer package.json / metadata version mismatch")
    if lock["packages"].get("", {}).get("dependencies", {}).get(PI_PACKAGE) != version:
        raise MirrorError(f"lockfile root does not describe {PI_PACKAGE}@{version}")

    # Rewrite every registry URL to the mirror so `npm ci` never leaves the host.
    rewritten = 0
    for entry in lock["packages"].values():
        resolved = entry.get("resolved")
        if isinstance(resolved, str) and resolved.startswith(NPM_REGISTRY_PREFIX):
            entry["resolved"] = PLACEHOLDER + "/npm/" + resolved[len(NPM_REGISTRY_PREFIX):]
            rewritten += 1
    write_json(lock_path, lock)
    log(f"    {rewritten} package URLs rewritten to the local mirror")

    return {
        "version": version,
        "lock": lock,
        "manifest": setup,
        "incoming": incoming_path,
        "latest": latest_path,
    }


def activate_release(incoming_path: str, latest_path: str) -> None:
    """Publish the new `latest` pointer (the atomic switch for clients)."""
    os.replace(incoming_path, latest_path)


def prune_releases(current_version: str, keep: int, log) -> list[str]:
    """Drop old release folders, keeping the newest `keep` (current included)."""
    api_dir = os.path.join(MIRROR, "api", "installer", "releases")
    if keep <= 0 or not os.path.isdir(api_dir):
        return []

    candidates = []
    for name in os.listdir(api_dir):
        path = os.path.join(api_dir, name)
        if name in ("latest", "latest.incoming") or not os.path.isdir(path):
            continue
        if not name[0].isdigit():
            continue
        candidates.append(name)

    candidates.sort(key=version_key, reverse=True)
    keep_set = set(candidates[:keep])
    keep_set.add(current_version)

    removed = []
    for name in candidates:
        if name in keep_set:
            continue
        shutil.rmtree(os.path.join(api_dir, name), ignore_errors=True)
        removed.append(name)
        log(f"    pruned old release {name}")
    return removed


def mirror_npm_tarballs(lock: dict, force: bool, log) -> tuple[int, int]:
    """Download every tarball referenced by the lockfile and verify integrity."""
    entries = [
        (name, entry)
        for name, entry in lock["packages"].items()
        if name and isinstance(entry.get("resolved"), str)
    ]
    log(f"==> npm tarballs ({len(entries)} packages)")

    total = 0
    downloaded = 0
    prefix = PLACEHOLDER + "/npm/"
    for index, (name, entry) in enumerate(entries, start=1):
        resolved = entry["resolved"]
        if not resolved.startswith(prefix):
            log(f"    - {name}: skipping non-registry source {resolved}")
            continue
        relative = resolved[len(prefix):]
        dest = os.path.join(MIRROR, "npm", *relative.split("/"))
        integrity = entry.get("integrity", "")

        if os.path.exists(dest) and not force:
            if verify_integrity(dest, integrity):
                total += os.path.getsize(dest)
                continue
            log(f"    ! {name}: cached file is corrupt, re-downloading")

        size = download(NPM_REGISTRY + relative, dest, log=log)
        if not verify_integrity(dest, integrity):
            os.remove(dest)
            raise MirrorError(f"integrity check failed for {name} ({relative})")
        total += size
        downloaded += 1
        log(f"    [{index}/{len(entries)}] {name}@{entry.get('version')} ({human(size)})")

    log(f"    {downloaded} downloaded, {len(entries) - downloaded} already present, {human(total)}")
    return downloaded, total


def mirror_node_dist(platforms: list[str], force: bool, log) -> dict:
    """Mirror SHASUMS256.txt plus the Node.js tarballs for the given platforms."""
    dist_dir = os.path.join(MIRROR, "nodejs", "dist", NODE_DIST_ALIAS)
    sums_path = os.path.join(dist_dir, "SHASUMS256.txt")

    log("==> Node.js checksums")
    download(f"{NODE_DIST}/SHASUMS256.txt", sums_path, log=log)

    sums: dict[str, str] = {}
    with open(sums_path, "r", encoding="utf-8") as handle:
        for line in handle:
            parts = line.split()
            if len(parts) == 2:
                sums[parts[1]] = parts[0]

    node_version = ""
    for name in sums:
        if name.startswith("node-v") and name.endswith(".tar.xz"):
            node_version = name.split("-")[1].lstrip("v")
            break
    if not node_version:
        raise MirrorError("could not determine the Node.js version from SHASUMS256.txt")

    log(f"==> Node.js v{node_version} ({', '.join(platforms)})")
    files: dict[str, dict] = {}
    for platform in platforms:
        file_name = f"node-v{node_version}-{platform}.tar.xz"
        if file_name not in sums:
            raise MirrorError(f"Node.js v{node_version} has no build for {platform}")
        dest = os.path.join(dist_dir, file_name)
        expected = sums[file_name]

        if os.path.exists(dest) and not force and sha256_file(dest) == expected:
            size = os.path.getsize(dest)
            log(f"    {platform}: present ({human(size)})")
        else:
            size = download(f"{NODE_DIST}/{file_name}", dest, log=log)
            actual = sha256_file(dest)
            if actual != expected:
                os.remove(dest)
                raise MirrorError(f"sha256 mismatch for {file_name}: {actual} != {expected}")
            log(f"    {platform}: {file_name} ({human(size)})")

        files[platform] = {"file": file_name, "size": size, "sha256": expected}

    return {"version": node_version, "files": files}


def write_manifest_summary(pi: dict, node: dict) -> None:
    write_json(
        os.path.join(MIRROR, "MANIFEST.json"),
        {
            "pi": {"version": pi["version"], "package": PI_PACKAGE},
            "node": node,
            "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        },
    )


def write_status(status: dict) -> None:
    try:
        write_json(STATUS_PATH, status)
    except OSError:
        pass


def read_status() -> dict:
    try:
        return read_json(STATUS_PATH)
    except (OSError, ValueError):
        return {}


# ------------------------------------------------------------- public entrypoint


def sync(
    force: bool = False,
    node_platforms: list[str] | None = None,
    keep_releases: int = DEFAULT_KEEP_RELEASES,
    log=print,
) -> dict:
    """Bring the mirror up to date with the upstream sources.

    Raises MirrorError on failure; the mirror keeps serving the previous
    artefacts because every file is replaced atomically.
    """
    platforms = node_platforms or DEFAULT_NODE_PLATFORMS
    previous = read_status().get("piVersion")
    started = now_iso()
    write_status({"lastAttempt": started, "ok": None, "piVersion": previous})
    log(f"[sync] starting (previous pi version: {previous or 'none'})")

    pi = mirror_installer_release(force, log)
    downloaded, _ = mirror_npm_tarballs(pi["lock"], force, log)
    node = mirror_node_dist(platforms, force, log)

    write_manifest_summary(pi, node)
    activate_release(pi["incoming"], pi["latest"])
    removed = prune_releases(pi["version"], keep_releases, log)

    result = {
        "lastAttempt": started,
        "lastSuccess": now_iso(),
        "ok": True,
        "piVersion": pi["version"],
        "nodeVersion": node["version"],
        "packageCount": len([name for name in pi["lock"]["packages"] if name]),
        "downloadedPackages": downloaded,
        "prunedReleases": removed,
        "error": None,
    }
    write_status(result)

    if previous and previous != pi["version"]:
        log(f"[sync] pi updated {previous} -> {pi['version']}")
    else:
        log(f"[sync] up to date: pi {pi['version']}, node v{node['version']}")
    return result


def record_failure(error: str, started: str) -> None:
    status = read_status()
    status.update({"lastAttempt": started, "ok": False, "error": error})
    write_status(status)


def main() -> int:
    parser = argparse.ArgumentParser(description="Mirror everything pi.dev/install.sh needs.")
    parser.add_argument("--force", action="store_true", help="re-download files that already exist")
    parser.add_argument(
        "--node-platforms",
        default=" ".join(DEFAULT_NODE_PLATFORMS),
        help="space separated Node.js builds to mirror (default: %(default)s)",
    )
    parser.add_argument(
        "--keep-releases",
        type=int,
        default=DEFAULT_KEEP_RELEASES,
        help="number of pi releases to keep, 0 disables pruning (default: %(default)s)",
    )
    args = parser.parse_args()

    os.makedirs(MIRROR, exist_ok=True)
    started = now_iso()
    try:
        result = sync(
            force=args.force,
            node_platforms=args.node_platforms.split(),
            keep_releases=args.keep_releases,
        )
    except MirrorError as error:
        record_failure(str(error), started)
        print(f"[sync] failed: {error}", file=sys.stderr)
        return 1

    print("")
    print(f"mirror ready in {MIRROR}")
    print(f"  pi    {result['piVersion']}")
    print(f"  node  v{result['nodeVersion']}")
    print(f"  pkgs  {result['packageCount']}")
    print("")
    print("start the service with:")
    print("  python3 serve.py --host 0.0.0.0 --port 8931")
    return 0


if __name__ == "__main__":
    sys.exit(main())