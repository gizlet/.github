#!/usr/bin/env python3
"""Upload a development build of a hosted gizlet from GitHub Actions.

Follows gizlet/gizlet's docs/hosted-publish.md: it inspects gizlet.toml, opens a
build with the size and sha256 of every store file and .gzl package, uploads only
the blobs the Store does not have yet, submits the build and waits for the
Store's checks. Standard library only.

    upload.py --packages DIR [--project DIR] [--site URL] [--timeout-minutes N]

It authenticates with a GitHub Actions OIDC token (ACTIONS_ID_TOKEN_REQUEST_URL
and ACTIONS_ID_TOKEN_REQUEST_TOKEN, present when the job has id-token: write)
and writes the result to GITHUB_STEP_SUMMARY and GITHUB_OUTPUT when they are set.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath

AUDIENCE = "https://gizlet.io/api"
CLIENT = "github-actions"
USER_AGENT = "gizlet-hosted-build/1 (+https://github.com/gizlet/.github)"
# GitHub's OIDC tokens expire five minutes after they are issued.
TOKEN_MAX_AGE = 240
POLL_INTERVAL = 10
# Waits before each retry of a request that failed on the network or with one of these statuses.
RETRY_DELAYS = (2, 5, 15, 30)
RETRY_STATUSES = frozenset({500, 502, 503, 504})
BLOB_RETRY_STATUSES = RETRY_STATUSES | {408, 429}
WAITING = frozenset({"pending", "uploading", "mirroring", "checking"})

# GitHub user names: alphanumerics and single inner hyphens, at most 39 characters.
OWNER = r"[a-z0-9](?:[a-z0-9]|-(?=[a-z0-9])){0,38}"
SLUG = r"[a-z0-9._-]{1,100}"
HOSTED_KEY = re.compile(rf"gizlet\.io/({OWNER})/({SLUG})")
SHA256 = re.compile(r"[0-9a-f]{64}")

sleep = time.sleep
clock = time.monotonic


class Failure(Exception):
    """A problem to report as the step's error."""


class ApiError(Failure):
    def __init__(self, method: str, url: str, status: int, code: str, message: str, body: dict):
        self.status, self.code, self.body = status, code, body
        what = f"{code}: {message}" if code else message
        super().__init__(f"{method} {url} answered {status} ({what})")


def human_size(n: int) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024 or unit == "GiB":
            return f"{n} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    raise AssertionError


def command_escape(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def file_digest(path: Path) -> tuple[int, str]:
    h = hashlib.sha256()
    size = 0
    with path.open("rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
            size += len(chunk)
    return size, h.hexdigest()


def hosted_key(toml_text: str) -> str:
    try:
        data = tomllib.loads(toml_text)
    except tomllib.TOMLDecodeError as e:
        raise Failure(f"gizlet.toml is not valid TOML: {e}") from None
    hosted = data.get("hosted")
    if hosted is None or hosted == "":
        raise Failure(
            'gizlet.toml has no top-level hosted key. Add hosted = "gizlet.io/<owner>/<slug>", the key of the hosted '
            "gizlet this repository is bound to, before its [[packages]] tables."
        )
    if not isinstance(hosted, str):
        raise Failure("hosted in gizlet.toml must be a string such as \"gizlet.io/<owner>/<slug>\".")
    key = hosted.strip().lower()
    m = HOSTED_KEY.fullmatch(key)
    if not m or m.group(2) in (".", ".."):
        raise Failure(f'hosted = "{hosted}" in gizlet.toml is not a hosted gizlet key such as "gizlet.io/idy/rocket-snail".')
    return key


def package_pair(path: Path) -> tuple[str, str]:
    try:
        with zipfile.ZipFile(path) as z:
            manifest = json.loads(z.read("manifest.json"))
    except (zipfile.BadZipFile, KeyError, OSError, ValueError) as e:
        raise Failure(f"{path.name} has no readable manifest.json: {e}") from None
    if not isinstance(manifest, dict):
        raise Failure(f"{path.name}: manifest.json is not a JSON object.")
    target, tier = manifest.get("target"), manifest.get("tier")
    if not isinstance(target, str) or not isinstance(tier, str):
        raise Failure(f"{path.name}: manifest.json has no target and tier.")
    return target, tier


def repo_file(project: Path, name: object) -> Path:
    if not isinstance(name, str) or not name:
        raise Failure(f"The Store listed an invalid file name: {name!r}.")
    rel = PurePosixPath(name)
    if rel.is_absolute() or ".." in rel.parts or "\\" in name:
        raise Failure(f"gizlet.toml names {name}, which is outside the repository.")
    path = project.joinpath(*rel.parts)
    if not path.is_file():
        raise Failure(f"gizlet.toml names {name}, which is not a file in the repository.")
    return path


class Token:
    """The job's GitHub Actions OIDC token for the Store, fetched again before it expires."""

    def __init__(self, audience: str = AUDIENCE):
        self.audience = audience
        self.value: str | None = None
        self.fetched = 0.0

    def get(self, fresh: bool = False) -> str:
        if fresh or self.value is None or clock() - self.fetched > TOKEN_MAX_AGE:
            self.value = self._fetch()
            self.fetched = clock()
        return self.value

    def _fetch(self) -> str:
        url = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_URL")
        bearer = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN")
        if not url or not bearer:
            raise Failure("No GitHub Actions OIDC token: give the job that calls hosted-build.yml id-token: write.")
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode({"audience": self.audience})
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {bearer}", "User-Agent": USER_AGENT})
        for attempt in range(len(RETRY_DELAYS) + 1):
            try:
                with urllib.request.urlopen(req, timeout=20) as res:
                    value = json.load(res)["value"]
                break
            except (urllib.error.URLError, OSError, ValueError, KeyError) as e:
                if attempt == len(RETRY_DELAYS):
                    raise Failure(f"Could not get a GitHub Actions OIDC token: {e}") from None
                sleep(RETRY_DELAYS[attempt])
        print(f"::add-mask::{value}", flush=True)
        return value


class Store:
    def __init__(self, site: str, token: Token):
        self.site = site.rstrip("/")
        self.token = token

    def url(self, path: str) -> str:
        return f"{self.site}/api/v1{path}"

    def call(
        self,
        method: str,
        path: str,
        body: object = None,
        *,
        data: bytes | None = None,
        auth: bool = True,
        timeout: float = 60,
        retry: frozenset[int] = RETRY_STATUSES,
    ) -> tuple[int, dict]:
        url = self.url(path)
        headers = {"User-Agent": USER_AGENT, "X-Gizlet-Client": CLIENT, "Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        elif data is not None:
            headers["Content-Type"] = "application/octet-stream"
        refreshed = False
        attempt = 0
        while True:
            if auth:
                headers["Authorization"] = f"Bearer {self.token.get()}"
            req = urllib.request.Request(url, data=data, method=method, headers=headers)
            delay: float | None = None
            try:
                with urllib.request.urlopen(req, timeout=timeout) as res:
                    return res.status, parse_json(res.read())
            except urllib.error.HTTPError as e:
                payload = parse_json(e.read())
                err = payload.get("error") if isinstance(payload.get("error"), dict) else {}
                if e.code == 401 and auth and not refreshed:
                    # The token may have expired during a long upload: fetch a new one once.
                    self.token.get(fresh=True)
                    refreshed = True
                    continue
                if e.code not in retry or attempt == len(RETRY_DELAYS):
                    raise ApiError(method, url, e.code, str(err.get("code") or ""), str(err.get("message") or e.reason), payload) from None
                delay = retry_after(e.headers.get("Retry-After"), RETRY_DELAYS[attempt])
                reason = f"{e.code}"
            except (urllib.error.URLError, OSError) as e:
                if attempt == len(RETRY_DELAYS):
                    raise Failure(f"{method} {url} failed: {getattr(e, 'reason', e)}") from None
                delay = RETRY_DELAYS[attempt]
                reason = str(getattr(e, "reason", e))
            print(f"{method} {url}: {reason}; retrying in {delay:g} s", flush=True)
            sleep(delay)
            attempt += 1


def parse_json(raw: bytes) -> dict:
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def retry_after(header: str | None, default: float) -> float:
    try:
        return min(max(float(header), 0), 60) if header else default
    except ValueError:
        return default


class Summary:
    def __init__(self, key: str = ""):
        self.key = key
        self.rows: list[tuple[str, str]] = []
        self.notes: list[str] = []

    def add(self, name: str, value: str) -> None:
        self.rows = [r for r in self.rows if r[0] != name] + [(name, value)]

    def write(self, error: str | None = None) -> None:
        path = os.environ.get("GITHUB_STEP_SUMMARY")
        if not path:
            return
        lines = [f"### Hosted build of {self.key}" if self.key else "### Hosted build", ""]
        if self.rows:
            lines += ["| | |", "| --- | --- |"] + [f"| {n} | {v.replace('|', '&#124;')} |" for n, v in self.rows] + [""]
        lines += self.notes
        if error:
            lines += [f"**Failed:** {error}", ""]
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")


def set_outputs(**values: object) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as f:
        for name, value in values.items():
            f.write(f"{name}={value}\n")


class Build:
    def __init__(self, args: argparse.Namespace):
        self.project = Path(args.project)
        self.packages_dir = Path(args.packages)
        self.timeout = args.timeout_minutes * 60
        self.store = Store(args.site, Token())
        self.summary = Summary()

    def run(self) -> None:
        toml_path = self.project / "gizlet.toml"
        try:
            toml_text = toml_path.read_text(encoding="utf-8")
        except OSError:
            raise Failure("No gizlet.toml at the repository root.") from None
        key = hosted_key(toml_text)
        self.summary.key = key
        base = f"/gizlets/{key}"

        packages = sorted(p for p in self.packages_dir.glob("*.gzl") if p.is_file())
        if not packages:
            raise Failure(f"The package artifact has no .gzl files at its root ({self.packages_dir}).")

        _, inspected = self.store.call("POST", "/hosted/inspect", {"gizlet_toml": toml_text}, auth=False)
        if inspected.get("hosted") and str(inspected["hosted"]).lower() != key:
            raise Failure(f"The Store read hosted = {inspected['hosted']} from gizlet.toml, not {key}.")

        blobs: dict[str, Path] = {}
        files = []
        for name in inspected.get("files") or []:
            path = repo_file(self.project, name)
            size, digest = file_digest(path)
            files.append({"path": name, "size": size, "sha256": digest})
            blobs.setdefault(digest, path)

        wanted = {(p.get("target"), p.get("tier")) for p in inspected.get("packages") or []}
        found: dict[tuple[str, str], Path] = {}
        uploads = []
        for path in packages:
            pair = package_pair(path)
            if pair in found:
                raise Failure(f"{found[pair].name} and {path.name} are both {pair[0]} {pair[1]} packages.")
            if pair not in wanted:
                raise Failure(f"{path.name} is a {pair[0]} {pair[1]} package, which no [[packages]] entry in gizlet.toml describes.")
            found[pair] = path
            size, digest = file_digest(path)
            uploads.append({"target": pair[0], "tier": pair[1], "size": size, "sha256": digest})
            blobs.setdefault(digest, path)
        absent = sorted(wanted - found.keys(), key=str)
        if absent:
            raise Failure("The artifact has no package for the [[packages]] entries with " + ", ".join(
                f"target {target} and tier {tier}" for target, tier in absent
            ) + ".")

        _, opened = self.store.call(
            "POST", f"{base}/builds", {"gizlet_toml": toml_text, "files": files, "packages": uploads}
        )
        build, tag = opened["build"], opened["tag"]
        part_size = int(opened["part_size"])
        if part_size <= 0:
            raise Failure(f"The Store answered part_size {part_size}.")
        print(f"Opened build {build} of {key}: {tag}", flush=True)
        self.summary.add("Build", str(build))
        self.summary.add("Tag", f"`{tag}`")
        set_outputs(build=build, tag=tag, version=opened.get("version", tag.removeprefix("v")))

        sizes = {d: p.stat().st_size for d, p in blobs.items()}
        missing = opened.get("missing") or []
        sent = self.upload_blobs(base, missing, blobs, part_size)
        self.summary.add(
            "Uploaded", f"{len(missing)} of {len(blobs)} files ({human_size(sent)}); the Store had the rest"
            if len(missing) < len(blobs) else f"{len(blobs)} files ({human_size(sent)})"
        )

        try:
            _, submitted = self.store.call("POST", f"{base}/builds/{build}/submit")
        except ApiError as e:
            if e.status != 409 or e.code != "incomplete":
                raise
            # A part was lost along the way: send the blobs the Store still lacks once more.
            again = []
            for digest in e.body.get("missing") or []:
                size = sizes.get(str(digest).lower(), 0)
                again.append({"sha256": digest, "size": size, "parts": max(1, math.ceil(size / part_size))})
            print(f"The Store still lacks {len(again)} blobs; uploading them again", flush=True)
            self.upload_blobs(base, again, blobs, part_size)
            _, submitted = self.store.call("POST", f"{base}/builds/{build}/submit")

        share_url = submitted.get("share_url") or ""
        status_url = submitted.get("status_url") or self.store.url(f"{base}/releases/{urllib.parse.quote(tag, safe='')}")
        if share_url:
            print(f"Share link: {share_url}", flush=True)
            self.summary.add("Share link", share_url)
            set_outputs(share_url=share_url)
        self.summary.add("Status", str(submitted.get("status") or "checking"))
        self.wait(tag, status_url, share_url)

    def upload_blobs(self, base: str, missing: list, blobs: dict[str, Path], part_size: int) -> int:
        sent = 0
        for blob in missing:
            digest = str(blob.get("sha256", "")).lower()
            if not SHA256.fullmatch(digest) or digest not in blobs:
                raise Failure(f"The Store asked for blob {digest or blob!r}, which this build does not include.")
            path = blobs[digest]
            size = path.stat().st_size
            parts = int(blob.get("parts") or 1)
            if int(blob.get("size", size)) != size or parts != max(1, math.ceil(size / part_size)):
                raise Failure(f"The Store expects {path.name} as {blob.get('size')} bytes in {parts} parts of {part_size} bytes; it is {size} bytes.")
            print(f"Uploading {path.name} ({human_size(size)}, {parts} part{'s' if parts > 1 else ''})", flush=True)
            with path.open("rb") as f:
                for part in range(1, parts + 1):
                    f.seek((part - 1) * part_size)
                    chunk = f.read(part_size)
                    self.store.call(
                        "PUT", f"{base}/blobs/{digest}/{part}", data=chunk, timeout=600, retry=BLOB_RETRY_STATUSES
                    )
                    sent += len(chunk)
        return sent

    def wait(self, tag: str, status_url: str, share_url: str) -> None:
        if not status_url.startswith(("https://", "http://")):
            raise Failure(f"The Store answered status_url {status_url!r}.")
        deadline = clock() + self.timeout
        last = None
        while True:
            req = urllib.request.Request(
                status_url, headers={"User-Agent": USER_AGENT, "X-Gizlet-Client": CLIENT, "Accept": "application/json"}
            )
            try:
                with urllib.request.urlopen(req, timeout=20) as res:
                    release = parse_json(res.read())
            except (urllib.error.URLError, OSError) as e:
                release = {}
                print(f"Store status: {getattr(e, 'code', None) or getattr(e, 'reason', e)}", flush=True)
            status = release.get("status")
            if status == "ready":
                self.summary.add("Status", "ready")
                visibility = release.get("visibility")
                if visibility:
                    print(f"Visibility: {visibility}", flush=True)
                    reason = release.get("visibility_reason")
                    self.summary.add("Visibility", f"{visibility} ({reason})" if reason else str(visibility))
                for warning in release.get("warnings") or []:
                    print(f"::warning::{command_escape(str(warning))}", flush=True)
                    self.summary.notes.append(f"- Warning: {warning}")
                print(f"{tag} is ready.", flush=True)
                return
            if status == "failed":
                self.summary.add("Status", "failed")
                raise Failure(f"The Store's checks failed for {tag}: {release.get('error') or 'no reason given'}")
            if status and status != last:
                print(f"Store status: {status}", flush=True)
                last = status
                if status not in WAITING:
                    print(f"::notice::Unknown Store status {command_escape(str(status))}; still waiting", flush=True)
            if clock() >= deadline:
                raise Failure(
                    f"Timed out after {self.timeout / 60:g} minutes waiting for the Store's checks of {tag}"
                    + (f"; it may still become ready at {share_url}." if share_url else ".")
                )
            sleep(min(POLL_INTERVAL, max(0.0, deadline - clock())) or 0.1)


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--packages", required=True, help="directory with the .gzl packages at its root")
    p.add_argument("--project", default=".", help="repository root, with gizlet.toml (default: .)")
    p.add_argument("--site", default="https://gizlet.io", help="Store site (default: https://gizlet.io)")
    p.add_argument("--timeout-minutes", type=float, default=10, help="how long to wait for the checks (default: 10)")
    args = p.parse_args(argv)
    if not re.fullmatch(r"https?://[^/\s]+/?", args.site):
        p.error(f"--site must be an origin such as https://gizlet.io, not {args.site}")
    if args.timeout_minutes <= 0:
        p.error("--timeout-minutes must be positive")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    build = Build(args)
    try:
        try:
            build.run()
        except (KeyError, TypeError, ValueError) as e:
            raise Failure(f"Unexpected answer from the Store: {type(e).__name__} {e}") from e
    except Failure as e:
        print(f"::error::{command_escape(str(e))}", flush=True)
        build.summary.write(str(e))
        return 1
    build.summary.write()
    return 0


if __name__ == "__main__":
    sys.exit(main())
