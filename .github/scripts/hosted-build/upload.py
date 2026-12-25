#!/usr/bin/env python3
"""Upload a development build of a hosted gizlet from GitHub Actions.

Follows gizlet/gizlet's docs/hosted-publish.md: it inspects gizlet.toml, opens a
build (Step 1) with store art and hosted (`download = true`) `.gzla` shared
asset pack metadata using GitHub Actions OIDC, locally patches the assigned
`<version>-dev.<build>` (and Schema 4/5 `assets` when declared) into each
`.gzl`'s `manifest.json` and `CHECKSUMS` without unpacking large payloads,
registers the patched packages (Step 2), uploads only missing blobs concurrently
in 16 MiB parts using the per-build `upload_token` (Step 3), submits the build
(Step 4), and waits for the Store's read-only checks. Standard library only.

    upload.py --packages DIR [--project DIR] [--site URL] [--timeout-minutes N] [--reuse-assets]

It authenticates Step 1 with a GitHub Actions OIDC token
(ACTIONS_ID_TOKEN_REQUEST_URL and ACTIONS_ID_TOKEN_REQUEST_TOKEN, present when
the job has id-token: write) and writes the result to GITHUB_STEP_SUMMARY and
GITHUB_OUTPUT when they are set.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import struct
import sys
import time
import tomllib
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib

AUDIENCE = "https://gizlet.io/api"
CLIENT = "github-actions"
USER_AGENT = "gizlet-hosted-build/2 (+https://github.com/gizlet/.github)"
# GitHub's OIDC tokens expire five minutes after they are issued.
TOKEN_MAX_AGE = 240
POLL_INTERVAL = 10
PART_TIMEOUT = 120
UPLOAD_WORKERS = 3
# Waits before each retry of a request that failed on the network or with one of these statuses.
RETRY_DELAYS = (2, 4, 8, 16)
RETRY_STATUSES = frozenset({500, 502, 503, 504})
BLOB_RETRY_STATUSES = RETRY_STATUSES | {408, 425, 429}
WAITING = frozenset({"pending", "uploading", "mirroring", "checking", "scanning"})

EOCD_SIG = 0x06054B50
CENTRAL_SIG = 0x02014B50
LOCAL_SIG = 0x04034B50
MAX_META_BYTES = 4 * 1024 * 1024
MAX_ASSET_JSON_BYTES = 64 * 1024
MAX_ZIP_ENTRIES = 20_000
MAX_CD_BYTES = 8 * 1024 * 1024

# GitHub user names: alphanumerics and single inner hyphens, at most 39 characters.
OWNER = r"[a-z0-9](?:[a-z0-9]|-(?=[a-z0-9])){0,38}"
SLUG = r"[a-z0-9._-]{1,100}"
HOSTED_KEY = re.compile(rf"gizlet\.io/({OWNER})/({SLUG})")
SHA256 = re.compile(r"[0-9a-f]{64}")
ASSET_PACK_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,31}$")
ASSET_JSON_ALLOWED_KEYS = frozenset({"schema", "id", "name", "mount"})
ASSET_JSON_FORBIDDEN_KEYS = frozenset({"version", "target", "tier"})
ASSET_KINDS = ("dir", "file")
MANIFEST_ASSET_KEYS = frozenset({"name", "mount", "size", "sha256"})
MANIFEST_ASSET_KEYS_V5 = frozenset(
    {"name", "mount", "kind", "download", "required", "title", "titles", "detect", "size", "sha256"}
)
CHECKSUM_MANIFEST_LINE = re.compile(r"^([0-9a-fA-F]{64})( [ *])manifest\.json(\r?)$")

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


# Zero-copy ZIP version patcher (matches gizlet/gizlet public/static/app/zip-patch.js).


class RawBlob:
    """An unmodified file on disk exposed via the same streaming range interface as PatchedZip."""

    def __init__(self, path: Path, name: str):
        self.path = path
        self.name = name
        h = hashlib.sha256()
        size = 0
        with path.open("rb") as f:
            while chunk := f.read(1 << 20):
                h.update(chunk)
                size += len(chunk)
        self.size = size
        self.sha256 = h.hexdigest()

    def read_range(self, offset: int, length: int) -> bytes:
        with self.path.open("rb") as f:
            f.seek(offset)
            data = f.read(length)
        if len(data) != length:
            raise Failure(f"{self.name} changed while uploading.")
        return data


def _inflate_raw_capped(comp: bytes, limit: int, label: str) -> bytes:
    try:
        dec = zlib.decompressobj(-zlib.MAX_WBITS)
        out = dec.decompress(comp, limit + 1)
        if len(out) > limit or dec.unconsumed_tail:
            raise Failure(f"{label} is too large to read")
        tail = dec.flush()
        if len(out) + len(tail) > limit:
            raise Failure(f"{label} is too large to read")
        return out + tail
    except zlib.error as e:
        raise Failure(f"{label} could not be decompressed ({e})") from None


def _build_stored_entry(name: str, data: bytes, template: dict) -> tuple[bytes, Callable[[int], bytes]]:
    name_bytes = name.encode("utf-8")
    crc = zlib.crc32(data) & 0xFFFFFFFF
    local = (
        struct.pack(
            "<IHHHHHIIIHH",
            LOCAL_SIG,
            20,
            0,
            0,
            template["time"],
            template["date"],
            crc,
            len(data),
            len(data),
            len(name_bytes),
            0,
        )
        + name_bytes
        + data
    )

    def central(offset: int) -> bytes:
        return (
            struct.pack(
                "<IHHHHHHIIIHHHHHII",
                CENTRAL_SIG,
                template["made_by"],
                20,
                0,
                0,
                template["time"],
                template["date"],
                crc,
                len(data),
                len(data),
                len(name_bytes),
                0,
                0,
                0,
                0,
                template["external"],
                offset,
            )
            + name_bytes
        )

    return local, central


def _is_exact_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _landing_name(name: str) -> str:
    trimmed = name[:-1] if name.endswith("/") else name
    return unicodedata.normalize("NFC", trimmed).lower()


def _canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _normalize_detect_rules(raw: object) -> object:
    if not isinstance(raw, list):
        return raw
    out_rules: list[object] = []
    for rule in raw:
        if not isinstance(rule, dict):
            out_rules.append(rule)
            continue
        out: dict[str, object] = {}
        for k, v in rule.items():
            if k == "root" and v == "":
                continue
            if k in ("dirs", "exclude", "sha256", "checks") and isinstance(v, list) and len(v) == 0:
                continue
            if k == "checks" and isinstance(v, list):
                norm_checks: list[object] = []
                for chk in v:
                    if not isinstance(chk, dict):
                        norm_checks.append(chk)
                        continue
                    c_out: dict[str, object] = {}
                    for ck, cv in chk.items():
                        if ck == "head_bytes" and _is_exact_int(cv) and cv == 4096 and "contains" in chk:
                            continue
                        c_out[ck] = cv
                    norm_checks.append(c_out)
                out[k] = norm_checks
                continue
            out[k] = v
        out_rules.append(out)
    return out_rules


def _is_schema5_asset(a: dict) -> bool:
    return (
        a.get("kind", "dir") != "dir"
        or a.get("download", True) is False
        or a.get("required", True) is False
        or bool(a.get("title"))
        or bool(a.get("titles"))
        or bool(a.get("detect"))
    )


def _format_manifest_asset(a: dict, schema: int) -> dict:
    if schema == 4:
        return {
            "name": str(a["name"]),
            "mount": "" if a.get("mount") is None else str(a["mount"]),
            "size": int(a["size"]),
            "sha256": str(a["sha256"]).lower(),
        }
    download = a.get("download", True) is not False
    out: dict[str, object] = {"name": str(a["name"])}
    if a.get("title"):
        out["title"] = str(a["title"])
    if isinstance(a.get("titles"), dict) and a["titles"]:
        out["titles"] = dict(a["titles"])
    out["kind"] = str(a.get("kind") or "dir")
    out["mount"] = "" if a.get("mount") is None else str(a["mount"])
    out["download"] = download
    out["required"] = a.get("required", True) is not False
    if isinstance(a.get("detect"), list) and a["detect"]:
        out["detect"] = a["detect"]
    if download:
        out["size"] = int(a["size"])
        out["sha256"] = str(a["sha256"]).lower()
    return out


def _manifest_assets_match(got: object, expected: list[dict], schema: int = 4) -> bool:
    if not isinstance(got, list) or len(got) != len(expected):
        return False
    allowed_keys = MANIFEST_ASSET_KEYS_V5 if schema == 5 else MANIFEST_ASSET_KEYS
    for item, exp in zip(got, expected):
        if not isinstance(item, dict) or not set(item.keys()).issubset(allowed_keys):
            return False
        got_mount = "" if "mount" not in item else item["mount"]
        if schema == 4:
            if (
                item.get("name") != exp["name"]
                or got_mount != exp["mount"]
                or not _is_exact_int(item.get("size"))
                or item.get("size") != exp["size"]
                or item.get("sha256") != exp["sha256"]
            ):
                return False
            continue

        exp_download = exp.get("download", True) is not False
        got_kind = "dir" if "kind" not in item else item["kind"]
        got_download = True if "download" not in item else item["download"]
        got_required = True if "required" not in item else item["required"]
        if not exp_download and ("size" in item or "sha256" in item):
            return False
        got_titles = {} if "titles" not in item else item["titles"]
        exp_titles = exp.get("titles") or {}
        if not isinstance(got_titles, dict) or _canonical_json(got_titles) != _canonical_json(exp_titles):
            return False
        raw_got_detect = [] if "detect" not in item else item["detect"]
        exp_detect = exp.get("detect") or []
        if _canonical_json(_normalize_detect_rules(raw_got_detect)) != _canonical_json(
            _normalize_detect_rules(exp_detect)
        ):
            return False
        hosted_ok = (not exp_download) or (
            _is_exact_int(item.get("size"))
            and item.get("size") == exp["size"]
            and item.get("sha256") == exp["sha256"]
        )
        if (
            item.get("name") != exp["name"]
            or not isinstance(got_mount, str)
            or got_mount != exp["mount"]
            or got_kind != exp.get("kind", "dir")
            or not isinstance(got_download, bool)
            or got_download != exp_download
            or not isinstance(got_required, bool)
            or got_required != (exp.get("required", True) is not False)
            or item.get("title") != exp.get("title")
            or not hosted_ok
        ):
            return False
    return True


class PatchedZip:
    """Zero-copy virtual `.gzl` archive with `manifest.json` (`version`, and optional Schema 4/5 `assets`) and `CHECKSUMS` updated."""

    def __init__(
        self,
        path: Path,
        name: str,
        size: int,
        sha256: str,
        manifest: dict,
        patched: bool,
        segments: list[tuple[str, int, int]],
        tail: bytes,
        assets_patched: bool = False,
        target_schema: int | None = None,
    ):
        self.path = path
        self.name = name
        self.size = size
        self.sha256 = sha256
        self.manifest = manifest
        self.patched = patched
        self.assets_patched = assets_patched
        self.target_schema = target_schema
        self._segments = segments
        self._tail = tail

    @classmethod
    def open(
        cls,
        path: Path,
        target_version: str,
        *,
        expected_assets: list[dict] | None = None,
        expected_kind: str | None = None,
        merge_hosted_only: bool = False,
    ) -> PatchedZip:
        name = path.name
        with path.open("rb") as f:
            file_size = os.fstat(f.fileno()).st_size
            if file_size < 22:
                raise Failure(f"{name}: not a ZIP archive")
            tail_len = min(file_size, 65_557)
            f.seek(file_size - tail_len)
            tail_bytes = f.read(tail_len)

            eocd_pos = -1
            for i in range(len(tail_bytes) - 22, -1, -1):
                if (
                    struct.unpack_from("<I", tail_bytes, i)[0] == EOCD_SIG
                    and i + 22 + struct.unpack_from("<H", tail_bytes, i + 20)[0] == len(tail_bytes)
                ):
                    eocd_pos = i
                    break
            if eocd_pos < 0:
                raise Failure(f"{name}: not a ZIP archive")

            disk, cd_disk, count_disk, count, dir_size, dir_offset = struct.unpack_from("<HHHHII", tail_bytes, eocd_pos + 4)
            if disk != 0 or cd_disk != 0 or count_disk != count:
                raise Failure(f"{name}: spans several disks")
            if count == 0xFFFF or dir_size == 0xFFFFFFFF or dir_offset == 0xFFFFFFFF:
                raise Failure(f"{name}: uses ZIP64, which is not supported")
            eocd_abs = file_size - tail_len + eocd_pos
            if count > MAX_ZIP_ENTRIES:
                raise Failure(f"{name}: has more than {MAX_ZIP_ENTRIES} files")
            if dir_size > MAX_CD_BYTES or dir_offset + dir_size > eocd_abs:
                raise Failure(f"{name}: has a damaged central directory")

            f.seek(dir_offset)
            cd = f.read(dir_size)
            if len(cd) != dir_size:
                raise Failure(f"{name}: has a damaged central directory")

            entries = []
            p = 0
            for _ in range(count):
                if p + 46 > len(cd) or struct.unpack_from("<I", cd, p)[0] != CENTRAL_SIG:
                    raise Failure(f"{name}: has a damaged central directory")
                (
                    made_by,
                    _ver_need,
                    flags,
                    method,
                    mtime,
                    mdate,
                    crc,
                    compressed,
                    uncompressed,
                    name_len,
                    extra_len,
                    comment_len,
                    _disk_start,
                    _internal,
                    external,
                    offset,
                ) = struct.unpack_from("<HHHHHHIIIHHHHHII", cd, p + 4)
                end = p + 46 + name_len + extra_len + comment_len
                if end > len(cd):
                    raise Failure(f"{name}: has a damaged central directory")
                if compressed == 0xFFFFFFFF or uncompressed == 0xFFFFFFFF or offset == 0xFFFFFFFF:
                    raise Failure(f"{name}: uses ZIP64, which is not supported")
                if offset >= dir_offset:
                    raise Failure(f"{name}: has a damaged central directory")
                entries.append({
                    "name": cd[p + 46 : p + 46 + name_len].decode("utf-8", "replace"),
                    "record": cd[p:end],
                    "made_by": made_by,
                    "flags": flags,
                    "method": method,
                    "time": mtime,
                    "date": mdate,
                    "crc": crc,
                    "compressed": compressed,
                    "size": uncompressed,
                    "offset": offset,
                    "external": external,
                })
                p = end

            manifest_matches = [e for e in entries if e["name"] == "manifest.json"]
            checksums_matches = [e for e in entries if e["name"] == "CHECKSUMS"]
            if len(manifest_matches) != 1:
                raise Failure(f"{name}: " + ("has no manifest.json at its root" if not manifest_matches else "has manifest.json twice"))
            if len(checksums_matches) != 1:
                raise Failure(f"{name}: " + ("has no CHECKSUMS at its root" if not checksums_matches else "has CHECKSUMS twice"))
            manifest_entry = manifest_matches[0]
            checksums_entry = checksums_matches[0]

            def read_meta(entry: dict) -> bytes:
                ename = entry["name"]
                if entry["flags"] & 1:
                    raise Failure(f"{name}: has an encrypted {ename}")
                if entry["compressed"] > MAX_META_BYTES or entry["size"] > MAX_META_BYTES:
                    raise Failure(f"{name}: has a {ename} too large to read")
                f.seek(entry["offset"])
                lfh = f.read(30)
                if len(lfh) < 30 or struct.unpack_from("<I", lfh, 0)[0] != LOCAL_SIG:
                    raise Failure(f"{name}: has a damaged entry for {ename}")
                lname_len, lextra_len = struct.unpack_from("<HH", lfh, 26)
                f.seek(entry["offset"] + 30 + lname_len + lextra_len)
                comp = f.read(entry["compressed"])
                if len(comp) != entry["compressed"]:
                    raise Failure(f"{name}: has a damaged entry for {ename}")
                if entry["method"] == 0:
                    out = comp
                elif entry["method"] == 8:
                    out = _inflate_raw_capped(comp, MAX_META_BYTES, f"{name}: {ename}")
                else:
                    raise Failure(f"{name}: compresses {ename} with an unsupported method")
                if len(out) != entry["size"] or (zlib.crc32(out) & 0xFFFFFFFF) != entry["crc"]:
                    raise Failure(f"{name}: has a damaged {ename}")
                return out

            try:
                manifest = json.loads(read_meta(manifest_entry).decode("utf-8"))
                if not isinstance(manifest, dict):
                    raise ValueError("not an object")
            except (UnicodeDecodeError, ValueError):
                raise Failure(f"{name}: has a manifest.json that is not a JSON object") from None

            target_schema: int | None = None
            normalized_assets: list[dict] | None = None
            if expected_assets:
                if merge_hosted_only:
                    existing_assets = manifest.get("assets") if isinstance(manifest.get("assets"), list) else None
                    if not (_is_exact_int(manifest.get("schema")) and manifest.get("schema") == 5 and existing_assets is not None):
                        raise Failure(f"{name}: merge_hosted_only requires an existing schema 5 manifest with assets")
                    resolved_by_name = {str(a["name"]): a for a in expected_assets}
                    for a in expected_assets:
                        if a.get("download", True) is False:
                            raise Failure(f"{name}: merge_hosted_only cannot include non-hosted asset {a['name']!r}")
                        if not any(
                            isinstance(e, dict)
                            and e.get("name") == a["name"]
                            and e.get("download", True) is not False
                            for e in existing_assets
                        ):
                            raise Failure(
                                f"{name}: merge_hosted_only asset {a['name']!r} does not match an existing hosted slot"
                            )
                    target_schema = 5
                    normalized_assets = []
                    for e in existing_assets:
                        upd = resolved_by_name.get(e["name"]) if isinstance(e, dict) else None
                        if upd is None:
                            normalized_assets.append(e)
                        else:
                            normalized_assets.append(_format_manifest_asset({**e, **upd, "download": True}, 5))
                else:
                    target_schema = 5 if any(_is_schema5_asset(a) for a in expected_assets) else 4
                    normalized_assets = [_format_manifest_asset(a, target_schema) for a in expected_assets]

                manifest_kind = manifest.get("kind")
                if manifest_kind is not None:
                    if manifest_kind not in ("app", "service"):
                        raise Failure(f"{name}: manifest.json schema {target_schema} forbids kind {manifest_kind!r}")
                    if expected_kind is not None and manifest_kind != expected_kind:
                        raise Failure(f"{name}: manifest.json has kind {manifest_kind!r}, gizlet.toml says {expected_kind!r}")
                elif expected_kind is not None and expected_kind not in ("app", "service"):
                    raise Failure(f"{name}: manifest.json schema {target_schema} forbids kind {expected_kind!r}")

            version_matches = manifest.get("version") == target_version
            assets_need_patch = False
            if normalized_assets is not None and target_schema is not None:
                schema_ok = _is_exact_int(manifest.get("schema")) and manifest.get("schema") == target_schema
                kind_ok = manifest.get("kind") in ("app", "service")
                assets_ok = _manifest_assets_match(manifest.get("assets"), normalized_assets, target_schema)
                assets_need_patch = not (schema_ok and kind_ok and assets_ok)

            if version_matches and not assets_need_patch:
                segments = [("file", 0, file_size)]
                tail_buf = b""
                total_size = file_size
                patched = False
            else:
                manifest["version"] = target_version
                if normalized_assets is not None and target_schema is not None:
                    manifest["schema"] = target_schema
                    if manifest.get("kind") is None:
                        manifest["kind"] = expected_kind or "app"
                    manifest["assets"] = normalized_assets
                manifest_bytes = (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
                manifest_sum = hashlib.sha256(manifest_bytes).hexdigest()

                try:
                    checksums_text = read_meta(checksums_entry).decode("utf-8")
                except UnicodeDecodeError:
                    raise Failure(f"{name}: has a CHECKSUMS that is not UTF-8") from None

                replaced = 0
                out_lines = []
                for line in checksums_text.split("\n"):
                    m = CHECKSUM_MANIFEST_LINE.match(line)
                    if m:
                        replaced += 1
                        out_lines.append(f"{manifest_sum}{m.group(2)}manifest.json{m.group(3)}")
                    else:
                        out_lines.append(line)
                if replaced != 1:
                    raise Failure(f"{name}: has a CHECKSUMS without exactly one line for manifest.json")
                checksums_bytes = "\n".join(out_lines).encode("utf-8")

                all_by_offset = sorted(entries, key=lambda e: e["offset"])
                next_start: dict[int, int] = {}
                for idx, curr in enumerate(all_by_offset):
                    nxt = all_by_offset[idx + 1]["offset"] if idx + 1 < len(all_by_offset) else dir_offset
                    if nxt <= curr["offset"]:
                        raise Failure(f"{name}: has overlapping or duplicate entry offsets")
                    next_start[id(curr)] = nxt

                segments = []

                def push_file_range(off: int, length: int) -> None:
                    if length <= 0:
                        return
                    if segments and segments[-1][0] == "file" and segments[-1][1] + segments[-1][2] == off:
                        prev_kind, prev_off, prev_len = segments[-1]
                        segments[-1] = (prev_kind, prev_off, prev_len + length)
                    else:
                        segments.append(("file", off, length))

                pos = 0
                if all_by_offset and all_by_offset[0]["offset"] > 0:
                    push_file_range(0, all_by_offset[0]["offset"])
                    pos = all_by_offset[0]["offset"]

                new_offset: dict[int, int] = {}
                for e in all_by_offset:
                    if e is manifest_entry or e is checksums_entry:
                        continue
                    span_len = next_start[id(e)] - e["offset"]
                    if span_len < 30:
                        raise Failure(f"{name}: has a damaged entry for {e['name']}")
                    new_offset[id(e)] = pos
                    push_file_range(e["offset"], span_len)
                    pos += span_len

                m_local, m_central = _build_stored_entry("manifest.json", manifest_bytes, manifest_entry)
                c_local, c_central = _build_stored_entry("CHECKSUMS", checksums_bytes, checksums_entry)

                m_offset = pos
                pos += len(m_local)
                c_offset = pos
                pos += len(c_local)

                dir_start = pos
                records = []
                for e in entries:
                    if e is manifest_entry:
                        records.append(m_central(m_offset))
                    elif e is checksums_entry:
                        records.append(c_central(c_offset))
                    else:
                        rec = bytearray(e["record"])
                        struct.pack_into("<I", rec, 42, new_offset[id(e)])
                        records.append(bytes(rec))
                new_dir_size = sum(len(r) for r in records)
                eocd = struct.pack(
                    "<IHHHHIIH",
                    EOCD_SIG,
                    0,
                    0,
                    len(entries),
                    len(entries),
                    new_dir_size,
                    dir_start,
                    0,
                )
                total_size = dir_start + new_dir_size + len(eocd)
                if total_size > 0xFFFFFFFF:
                    raise Failure(f"{name}: would need ZIP64, which is not supported")
                tail_buf = b"".join([m_local, c_local, *records, eocd])
                segments.append(("mem", 0, len(tail_buf)))
                patched = True

            h = hashlib.sha256()
            for kind, seg_off, seg_len in segments:
                if kind == "file":
                    f.seek(seg_off)
                    rem = seg_len
                    while rem > 0:
                        chunk = f.read(min(1 << 20, rem))
                        if not chunk:
                            raise Failure(f"{name} changed while hashing.")
                        h.update(chunk)
                        rem -= len(chunk)
                else:
                    h.update(tail_buf[seg_off : seg_off + seg_len])
            digest = h.hexdigest()

        return cls(
            path,
            name,
            total_size,
            digest,
            manifest,
            patched,
            segments,
            tail_buf,
            assets_patched=assets_need_patch,
            target_schema=target_schema,
        )

    def read_range(self, offset: int, length: int) -> bytes:
        if offset < 0 or length < 0 or offset + length > self.size:
            raise Failure(f"{self.name}: requested range [{offset}, {offset + length}) exceeds size {self.size}")
        if length == 0:
            return b""
        out = bytearray()
        want_start = offset
        want_end = offset + length
        cursor = 0
        file_obj = None
        try:
            for kind, seg_off, seg_len in self._segments:
                seg_start = cursor
                seg_end = cursor + seg_len
                cursor = seg_end
                if seg_end <= want_start:
                    continue
                if seg_start >= want_end:
                    break
                take_start = max(want_start, seg_start) - seg_start
                take_len = min(want_end, seg_end) - max(want_start, seg_start)
                if kind == "file":
                    if file_obj is None:
                        file_obj = self.path.open("rb")
                    file_obj.seek(seg_off + take_start)
                    data = file_obj.read(take_len)
                    if len(data) != take_len:
                        raise Failure(f"{self.name} changed while uploading.")
                    out.extend(data)
                else:
                    out.extend(self._tail[seg_off + take_start : seg_off + take_start + take_len])
        finally:
            if file_obj is not None:
                file_obj.close()
        if len(out) != length:
            raise Failure(f"{self.name} read short ({len(out)} of {length} bytes).")
        return bytes(out)


def parse_toml(toml_text: str) -> dict:
    try:
        return tomllib.loads(toml_text)
    except tomllib.TOMLDecodeError as e:
        raise Failure(f"gizlet.toml is not valid TOML: {e}") from None


def hosted_key(toml_text: str) -> str:
    data = parse_toml(toml_text)
    hosted = data.get("hosted")
    if hosted is None or hosted == "":
        raise Failure(
            'gizlet.toml has no top-level hosted key. Add hosted = "gizlet.io/<owner>/<slug>", the key of the hosted '
            "gizlet this repository is bound to, before its [[packages]] tables."
        )
    if not isinstance(hosted, str):
        raise Failure('hosted in gizlet.toml must be a string such as "gizlet.io/<owner>/<slug>".')
    key = hosted.strip().lower()
    m = HOSTED_KEY.fullmatch(key)
    if not m or m.group(2) in (".", ".."):
        raise Failure(f'hosted = "{hosted}" in gizlet.toml is not a hosted gizlet key such as "gizlet.io/idy/rocket-snail".')
    return key


def read_asset_pack_meta(path: Path) -> dict[str, str]:
    """Read and validate root `asset.json` and container invariants of a `.gzla` shared asset pack."""
    try:
        with zipfile.ZipFile(path) as z:
            infos = z.infolist()
            asset_infos = []
            checksum_infos = []
            for info in infos:
                if info.flag_bits & 1:
                    raise Failure(f"{path.name}: contains encrypted entry {info.filename!r}.")
                land = _landing_name(info.filename)
                if land == "manifest.json" or land.endswith("/manifest.json"):
                    raise Failure(f"{path.name}: contains forbidden manifest.json ({info.filename!r}).")
                if land == ".gizlet" or land.startswith(".gizlet/"):
                    raise Failure(f"{path.name}: writes to reserved .gizlet/ directory ({info.filename!r}).")
                if info.filename == "asset.json" and not info.is_dir():
                    asset_infos.append(info)
                elif info.filename == "CHECKSUMS" and not info.is_dir():
                    checksum_infos.append(info)
            if len(asset_infos) != 1:
                raise Failure(
                    f"{path.name}: " + ("has no asset.json at its root." if not asset_infos else "has asset.json twice.")
                )
            if len(checksum_infos) != 1:
                raise Failure(
                    f"{path.name}: " + ("has no CHECKSUMS at its root." if not checksum_infos else "has CHECKSUMS twice.")
                )
            asset_info = asset_infos[0]
            if asset_info.file_size > MAX_ASSET_JSON_BYTES:
                raise Failure(f"{path.name}: asset.json is larger than 64 KiB.")
            with z.open(asset_info, "r") as stream:
                raw = stream.read(MAX_ASSET_JSON_BYTES + 1)
            if len(raw) > MAX_ASSET_JSON_BYTES:
                raise Failure(f"{path.name}: asset.json is larger than 64 KiB.")
            doc = json.loads(raw.decode("utf-8"))
    except Failure:
        raise
    except (zipfile.BadZipFile, zlib.error, KeyError, NotImplementedError, OSError, UnicodeDecodeError, ValueError) as e:
        raise Failure(f"{path.name} has no readable asset.json: {e}") from None

    if not isinstance(doc, dict):
        raise Failure(f"{path.name}: asset.json is not a JSON object.")
    for forbidden in ("version", "target", "tier"):
        if forbidden in doc:
            raise Failure(f"{path.name}: asset.json must not contain {forbidden}.")
    for field in doc:
        if field not in ASSET_JSON_ALLOWED_KEYS:
            raise Failure(f"{path.name}: asset.json has unexpected field {field!r}.")
    if not _is_exact_int(doc.get("schema")) or doc.get("schema") != 1:
        raise Failure(f"{path.name}: asset.json has schema {doc.get('schema')!r}; only 1 is supported.")
    app_id = doc.get("id")
    if not isinstance(app_id, str) or not app_id:
        raise Failure(f"{path.name}: asset.json has no valid id.")
    pack_name = doc.get("name")
    if not isinstance(pack_name, str) or not ASSET_PACK_NAME.fullmatch(pack_name):
        raise Failure(f"{path.name}: asset.json has invalid name {pack_name!r}.")
    mount = doc.get("mount", "")
    if not isinstance(mount, str):
        raise Failure(f"{path.name}: asset.json mount must be a string.")
    return {"id": app_id, "name": pack_name, "mount": mount}


def package_pair(path: Path) -> tuple[str, str]:
    try:
        with zipfile.ZipFile(path) as z:
            manifest = json.loads(z.read("manifest.json"))
    except (zipfile.BadZipFile, zlib.error, KeyError, NotImplementedError, OSError, ValueError) as e:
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
        bearer: str | None = None,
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
            headers["Content-Length"] = str(len(data))
        refreshed = False
        attempt = 0
        while True:
            if bearer is not None:
                headers["Authorization"] = f"Bearer {bearer}"
            elif auth:
                headers["Authorization"] = f"Bearer {self.token.get()}"
            req = urllib.request.Request(url, data=data, method=method, headers=headers)
            delay: float | None = None
            try:
                with urllib.request.urlopen(req, timeout=timeout) as res:
                    return res.status, parse_json(res.read())
            except urllib.error.HTTPError as e:
                try:
                    raw = e.read()
                finally:
                    e.close()
                payload = parse_json(raw)
                err = payload.get("error") if isinstance(payload.get("error"), dict) else {}
                if e.code == 401 and auth and bearer is None and not refreshed:
                    # The OIDC token may have expired: fetch a new one once.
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
        self.reuse_assets = bool(getattr(args, "reuse_assets", False))
        self.store = Store(args.site, Token())
        self.summary = Summary()

    def run(self) -> None:
        toml_path = self.project / "gizlet.toml"
        try:
            toml_text = toml_path.read_text(encoding="utf-8")
        except OSError:
            raise Failure("No gizlet.toml at the repository root.") from None
        toml_data = parse_toml(toml_text)
        key = hosted_key(toml_text)
        self.summary.key = key
        base = f"/gizlets/{key}"

        packages = sorted(p for p in self.packages_dir.glob("*.gzl") if p.is_file())
        if not packages:
            raise Failure(f"The package artifact has no .gzl files at its root ({self.packages_dir}).")
        asset_files = sorted(p for p in self.packages_dir.glob("*.gzla") if p.is_file())

        _, inspected = self.store.call("POST", "/hosted/inspect", {"gizlet_toml": toml_text}, auth=False)
        if inspected.get("hosted") and str(inspected["hosted"]).lower() != key:
            raise Failure(f"The Store read hosted = {inspected['hosted']} from gizlet.toml, not {key}.")

        expected_id = inspected.get("id") or toml_data.get("id")
        expected_kind = str(inspected.get("kind") or toml_data.get("kind") or "app")

        blobs: dict[str, RawBlob | PatchedZip] = {}
        art = []
        for name in inspected.get("files") or []:
            path = repo_file(self.project, name)
            blob = RawBlob(path, str(name))
            art.append({"path": name, "size": blob.size, "sha256": blob.sha256})
            blobs.setdefault(blob.sha256, blob)

        declared_assets: list[dict[str, object]] = []
        declared_by_name: dict[str, dict[str, object]] = {}
        for item in inspected.get("assets") or []:
            if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not item["name"]:
                raise Failure(f"The Store returned an invalid asset entry: {item!r}.")
            raw_mount = item.get("mount", "")
            mount = "" if raw_mount is None else raw_mount
            if not isinstance(mount, str):
                raise Failure(f"The Store returned an invalid mount for asset {item['name']!r}.")
            asset_kind = item.get("kind", "dir")
            if not isinstance(asset_kind, str) or asset_kind not in ASSET_KINDS:
                raise Failure(f"The Store returned an invalid kind {asset_kind!r} for asset {item['name']!r}.")
            download = item.get("download", True)
            if not isinstance(download, bool):
                raise Failure(f"The Store returned an invalid download flag for asset {item['name']!r}.")
            if asset_kind == "file" and download:
                raise Failure(
                    f'The Store returned kind = "file" with download = true for asset {item["name"]!r}; '
                    'kind = "file" requires download = false.'
                )
            required = item.get("required", True)
            if not isinstance(required, bool):
                raise Failure(f"The Store returned an invalid required flag for asset {item['name']!r}.")
            if item["name"] in declared_by_name:
                raise Failure(f"The Store returned duplicate asset entry {item['name']!r}.")
            entry: dict[str, object] = {
                "name": item["name"],
                "mount": mount,
                "kind": asset_kind,
                "download": download,
                "required": required,
                "file": str(item.get("file") or "") if download else "",
            }
            if item.get("title") is not None:
                if not isinstance(item["title"], str):
                    raise Failure(f"The Store returned an invalid title for asset {item['name']!r}.")
                if item["title"]:
                    entry["title"] = item["title"]
            if item.get("titles") is not None:
                if not isinstance(item["titles"], dict):
                    raise Failure(f"The Store returned invalid titles for asset {item['name']!r}.")
                if item["titles"]:
                    entry["titles"] = item["titles"]
            if item.get("detect") is not None:
                if not isinstance(item["detect"], list):
                    raise Failure(f"The Store returned invalid detect rules for asset {item['name']!r}.")
                if item["detect"]:
                    entry["detect"] = item["detect"]
            declared_assets.append(entry)
            declared_by_name[item["name"]] = entry

        found_assets: dict[str, Path] = {}
        for path in asset_files:
            meta = read_asset_pack_meta(path)
            if expected_id and meta["id"] != expected_id:
                raise Failure(f"{path.name}: asset.json has id {meta['id']!r}, expected {expected_id!r}.")
            aname = meta["name"]
            if aname not in declared_by_name:
                raise Failure(f"{path.name} is asset pack {aname!r}, which no [[assets]] entry in gizlet.toml describes.")
            if not declared_by_name[aname]["download"]:
                raise Failure(
                    f"{path.name} is for asset slot {aname!r}, which has download = false and must not be uploaded."
                )
            expected_mount = str(declared_by_name[aname]["mount"])
            if meta["mount"] != expected_mount:
                raise Failure(f"{path.name}: asset.json has mount {meta['mount']!r}, gizlet.toml says {expected_mount!r}.")
            if aname in found_assets:
                raise Failure(f"{found_assets[aname].name} and {path.name} are both asset pack {aname!r}.")
            found_assets[aname] = path

        asset_requests: list[dict] = []
        local_asset_blobs: dict[str, RawBlob] = {}
        absent_assets: list[str] = []
        for decl in declared_assets:
            if not decl["download"]:
                continue
            aname = str(decl["name"])
            if aname in found_assets:
                blob = RawBlob(found_assets[aname], found_assets[aname].name)
                asset_requests.append({"name": aname, "size": blob.size, "sha256": blob.sha256})
                local_asset_blobs[aname] = blob
                blobs.setdefault(blob.sha256, blob)
            elif self.reuse_assets:
                print(f"Asset pack {aname}: not in artifact, requesting reuse from latest ready release", flush=True)
                asset_requests.append({"name": aname, "reuse": True})
            else:
                absent_assets.append(aname)
        if absent_assets:
            raise Failure(
                "The artifact has no .gzla asset pack for hosted [[assets]] "
                + ", ".join(absent_assets)
                + ". Include *.gzla in the artifact, or pass --reuse-assets to reuse the latest ready release's asset packs."
            )

        wanted: dict[tuple[str, str], list[str]] = {}
        for p in inspected.get("packages") or []:
            pair = (p.get("target"), p.get("tier"))
            pkg_assets = [str(a) for a in (p.get("assets") or [])]
            for aname in pkg_assets:
                if aname not in declared_by_name:
                    raise Failure(f"The Store referenced undeclared asset pack {aname!r} for {pair[0]} {pair[1]}.")
            wanted[pair] = pkg_assets
        found: dict[tuple[str, str], Path] = {}
        for path in packages:
            pair = package_pair(path)
            if pair in found:
                raise Failure(f"{found[pair].name} and {path.name} are both {pair[0]} {pair[1]} packages.")
            if pair not in wanted:
                raise Failure(f"{path.name} is a {pair[0]} {pair[1]} package, which no [[packages]] entry in gizlet.toml describes.")
            found[pair] = path
        absent = sorted(wanted.keys() - found.keys(), key=str)
        if absent:
            raise Failure(
                "The artifact has no package for the [[packages]] entries with "
                + ", ".join(f"target {target} and tier {tier}" for target, tier in absent)
                + "."
            )

        # Step 1: Reserve build #N via OIDC and obtain per-build upload_token.
        open_body: dict[str, object] = {"gizlet_toml": toml_text, "art": art}
        if asset_requests:
            open_body["assets"] = asset_requests
        _, opened = self.store.call("POST", f"{base}/builds", open_body)
        build, tag = opened["build"], opened["tag"]
        version = str(opened.get("version") or str(tag).removeprefix("v"))
        part_size = int(opened["part_size"])
        upload_token = str(opened.get("upload_token") or "")
        if part_size <= 0 or not upload_token:
            raise Failure(f"The Store answered invalid build reservation (part_size={part_size}).")
        print(f"::add-mask::{upload_token}", flush=True)
        print(f"Opened build {build} of {key}: {tag}", flush=True)
        self.summary.add("Build", str(build))
        self.summary.add("Tag", f"`{tag}`")
        set_outputs(build=build, tag=tag, version=version)

        resolved_assets: list[dict] = []
        resolved_by_name: dict[str, dict] = {}
        if declared_assets:
            raw_resolved = opened.get("resolved_assets")
            if not isinstance(raw_resolved, list):
                raise Failure("The Store did not return resolved_assets for this build's [[assets]].")
            for item in raw_resolved:
                if not isinstance(item, dict):
                    raise Failure("The Store returned an invalid resolved_assets entry.")
                aname = str(item.get("name") or "")
                raw_mount = item.get("mount", "")
                mount = "" if raw_mount is None else raw_mount
                if not aname or not isinstance(mount, str):
                    raise Failure(f"The Store returned an invalid resolved_assets entry for {aname or item!r}.")
                if aname not in declared_by_name:
                    raise Failure(f"The Store returned unexpected asset slot {aname!r} in resolved_assets.")
                if aname in resolved_by_name:
                    raise Failure(f"The Store returned duplicate asset slot {aname!r} in resolved_assets.")
                decl = declared_by_name[aname]
                if mount != decl["mount"]:
                    raise Failure(
                        f"The Store resolved asset slot {aname!r} with mount {mount!r}, expected {decl['mount']!r}."
                    )
                slot_kind = item.get("kind", decl["kind"])
                if not isinstance(slot_kind, str) or slot_kind != decl["kind"]:
                    raise Failure(
                        f"The Store resolved asset slot {aname!r} with kind {slot_kind!r}, expected {decl['kind']!r}."
                    )
                slot_download = item.get("download", decl["download"])
                if not isinstance(slot_download, bool) or slot_download != decl["download"]:
                    raise Failure(
                        f"The Store resolved asset slot {aname!r} with download={slot_download!r}, expected {decl['download']!r}."
                    )
                slot_required = item.get("required", decl["required"])
                if not isinstance(slot_required, bool) or slot_required != decl["required"]:
                    raise Failure(
                        f"The Store resolved asset slot {aname!r} with required={slot_required!r}, expected {decl['required']!r}."
                    )
                resolved_entry: dict[str, object] = {
                    "name": aname,
                    "mount": mount,
                    "kind": slot_kind,
                    "download": slot_download,
                    "required": slot_required,
                }
                if "title" in item:
                    if item["title"] is not None:
                        if not isinstance(item["title"], str):
                            raise Failure(f"The Store returned an invalid title for asset slot {aname!r}.")
                        if item["title"]:
                            resolved_entry["title"] = item["title"]
                elif decl.get("title"):
                    resolved_entry["title"] = decl["title"]
                if "titles" in item:
                    if item["titles"] is not None:
                        if not isinstance(item["titles"], dict):
                            raise Failure(f"The Store returned invalid titles for asset slot {aname!r}.")
                        if item["titles"]:
                            resolved_entry["titles"] = item["titles"]
                elif decl.get("titles"):
                    resolved_entry["titles"] = decl["titles"]
                if "detect" in item:
                    if item["detect"] is not None:
                        if not isinstance(item["detect"], list):
                            raise Failure(f"The Store returned invalid detect rules for asset slot {aname!r}.")
                        if item["detect"]:
                            resolved_entry["detect"] = item["detect"]
                elif decl.get("detect"):
                    resolved_entry["detect"] = decl["detect"]

                if slot_download:
                    size = item.get("size")
                    sha256 = str(item.get("sha256") or "").lower()
                    if not _is_exact_int(size) or size <= 0 or not SHA256.fullmatch(sha256):
                        raise Failure(f"The Store returned an invalid resolved_assets entry for {aname!r}.")
                    if aname in local_asset_blobs:
                        local_blob = local_asset_blobs[aname]
                        if size != local_blob.size or sha256 != local_blob.sha256:
                            raise Failure(
                                f"The Store resolved asset pack {aname!r} with unexpected digest/size ({sha256}, {size} B)."
                            )
                    resolved_entry["file"] = str(item.get("file") or "")
                    resolved_entry["size"] = size
                    resolved_entry["sha256"] = sha256
                    resolved_entry["reused"] = bool(item.get("reused"))
                else:
                    if "size" in item or "sha256" in item:
                        raise Failure(f"The Store returned size/sha256 for unhosted asset slot {aname!r}.")

                resolved_by_name[aname] = resolved_entry
            missing_resolved = [str(a["name"]) for a in declared_assets if str(a["name"]) not in resolved_by_name]
            if missing_resolved:
                raise Failure(f"The Store did not resolve asset slots: {', '.join(missing_resolved)}.")
            resolved_assets = [resolved_by_name[str(a["name"])] for a in declared_assets]

        stage1_missing_assets = opened.get("missing_assets")
        if stage1_missing_assets is not None:
            if not isinstance(stage1_missing_assets, list):
                raise Failure("The Store returned an invalid missing_assets list.")
            hosted_local_blobs: dict[str, RawBlob | PatchedZip] = {b.sha256: b for b in local_asset_blobs.values()}
            self._normalize_missing(stage1_missing_assets, hosted_local_blobs, part_size)

        # Step 2: Patch each .gzl locally (zero-copy) to `version` (and Schema 4/5 `assets`) and register final SHA-256s.
        uploads = []
        for pair in sorted(found.keys()):
            pkg_asset_names = wanted[pair]
            pkg_expected_assets = [resolved_by_name[aname] for aname in pkg_asset_names] if pkg_asset_names else None
            patched = PatchedZip.open(
                found[pair],
                version,
                expected_assets=pkg_expected_assets,
                expected_kind=expected_kind,
            )
            if patched.patched:
                note = (
                    f"patched -> {version}, schema {patched.target_schema} + "
                    f"{len(pkg_expected_assets)} asset slot{'s' if len(pkg_expected_assets) != 1 else ''}"
                    if patched.assets_patched and pkg_expected_assets
                    else f"patched -> {version}"
                )
            else:
                note = f"already {version}" + (f", schema {patched.target_schema}" if pkg_expected_assets else "")
            print(f"Prepared {patched.name} ({human_size(patched.size)}, {note})", flush=True)
            uploads.append({"target": pair[0], "tier": pair[1], "size": patched.size, "sha256": patched.sha256})
            blobs.setdefault(patched.sha256, patched)

        _, registered = self.store.call(
            "PUT", f"{base}/builds/{build}/packages", {"packages": uploads}, auth=False, bearer=upload_token
        )
        part_size = int(registered.get("part_size") or part_size)
        missing = registered.get("missing") or []

        # Step 3: Concurrent 16 MiB x 3 uploads using upload_token only.
        normalized_missing = self._normalize_missing(missing, blobs, part_size)
        uploaded_shas = {item["sha256"] for item in normalized_missing}
        sent = self.upload_blobs(base, build, upload_token, normalized_missing, blobs, part_size)
        hosted_resolved_assets = [a for a in resolved_assets if a["download"]]
        local_resolved_assets = [a for a in resolved_assets if not a["download"]]
        total_blobs = len(set(blobs.keys()) | {a["sha256"] for a in hosted_resolved_assets})

        def update_transfer_summary() -> None:
            self.summary.add(
                "Uploaded",
                f"{len(uploaded_shas)} of {total_blobs} files ({human_size(sent)}); the Store had the rest"
                if len(uploaded_shas) < total_blobs
                else f"{total_blobs} files ({human_size(sent)})",
            )
            if resolved_assets:
                up_assets = [a for a in hosted_resolved_assets if a["sha256"] in uploaded_shas]
                re_assets = [a for a in hosted_resolved_assets if a["sha256"] not in uploaded_shas]
                parts_text = []
                if up_assets:
                    parts_text.append(f"{len(up_assets)} uploaded ({human_size(sum(a['size'] for a in up_assets))})")
                if re_assets:
                    parts_text.append(
                        f"{len(re_assets)} reused ({human_size(sum(a['size'] for a in re_assets))}, 0 B uploaded)"
                    )
                if local_resolved_assets:
                    parts_text.append(f"{len(local_resolved_assets)} local (0 B uploaded)")
                self.summary.add("Assets", ", ".join(parts_text))

        update_transfer_summary()

        # Step 4: Submit build (retry structured missing list once on 409 incomplete).
        try:
            _, submitted = self.store.call("POST", f"{base}/builds/{build}/submit", {}, auth=False, bearer=upload_token)
        except ApiError as e:
            if e.status != 409 or e.code != "incomplete":
                raise
            err = e.body.get("error") if isinstance(e.body.get("error"), dict) else {}
            left = err.get("missing") if "missing" in err else e.body.get("missing")
            again = self._normalize_missing(left or [], blobs, part_size)
            print(f"The Store still lacks {len(again)} blobs; uploading them again", flush=True)
            uploaded_shas.update(item["sha256"] for item in again)
            sent += self.upload_blobs(base, build, upload_token, again, blobs, part_size)
            update_transfer_summary()
            _, submitted = self.store.call("POST", f"{base}/builds/{build}/submit", {}, auth=False, bearer=upload_token)

        for asset in resolved_assets:
            if not asset["download"]:
                print(f"Asset slot {asset['name']}: local-only (download = false, 0 B uploaded)", flush=True)
            elif asset["sha256"] in uploaded_shas:
                print(f"Asset pack {asset['name']}: uploaded ({human_size(asset['size'])})", flush=True)
            elif asset["reused"]:
                print(
                    f"Asset pack {asset['name']}: reused from latest ready release ({human_size(asset['size'])}, 0 B uploaded)",
                    flush=True,
                )
            else:
                print(
                    f"Asset pack {asset['name']}: unchanged in Store ({human_size(asset['size'])}, 0 B uploaded)",
                    flush=True,
                )

        share_url = submitted.get("share_url") or ""
        status_url = submitted.get("status_url") or self.store.url(f"{base}/releases/{urllib.parse.quote(str(tag), safe='')}")
        if share_url:
            print(f"Share link: {share_url}", flush=True)
            self.summary.add("Share link", share_url)
            set_outputs(share_url=share_url)
        self.summary.add("Status", str(submitted.get("status") or "checking"))
        self.wait(str(tag), status_url, share_url)

    def _normalize_missing(self, items: list, blobs: dict[str, RawBlob | PatchedZip], part_size: int) -> list[dict]:
        out = []
        seen = set()
        for item in items:
            if isinstance(item, dict):
                digest = str(item.get("sha256", "")).lower()
                parts = int(item.get("parts") or 0)
                size = item.get("size")
            else:
                digest = str(item or "").lower()
                parts = 0
                size = None
            if not SHA256.fullmatch(digest) or digest not in blobs:
                raise Failure(f"The Store asked for blob {digest or item!r}, which this build does not include.")
            if digest in seen:
                continue
            seen.add(digest)
            blob = blobs[digest]
            expected_parts = max(1, math.ceil(blob.size / part_size))
            parts = parts or expected_parts
            if (size is not None and int(size) != blob.size) or parts != expected_parts:
                raise Failure(
                    f"The Store expects {blob.name} as {size} bytes in {parts} parts of {part_size} bytes; it is {blob.size} bytes."
                )
            out.append({"sha256": digest, "size": blob.size, "parts": parts})
        return out

    def upload_blobs(
        self,
        base: str,
        build: int,
        upload_token: str,
        missing: list,
        blobs: dict[str, RawBlob | PatchedZip],
        part_size: int,
    ) -> int:
        normalized = self._normalize_missing(missing, blobs, part_size)
        if not normalized:
            return 0
        tasks = []
        for item in normalized:
            digest = item["sha256"]
            blob = blobs[digest]
            parts = item["parts"]
            print(f"Uploading {blob.name} ({human_size(blob.size)}, {parts} part{'s' if parts > 1 else ''})", flush=True)
            for part in range(1, parts + 1):
                offset = (part - 1) * part_size
                length = max(0, min(part_size, blob.size - offset))
                tasks.append((digest, part, blob, offset, length))

        def upload_one(task: tuple[str, int, RawBlob | PatchedZip, int, int]) -> int:
            digest, part, blob, offset, length = task
            chunk = blob.read_range(offset, length)
            self.store.call(
                "PUT",
                f"{base}/builds/{build}/blobs/{digest}/{part}",
                data=chunk,
                auth=False,
                bearer=upload_token,
                timeout=PART_TIMEOUT,
                retry=BLOB_RETRY_STATUSES,
            )
            return len(chunk)

        sent = 0
        workers = min(UPLOAD_WORKERS, len(tasks))
        if workers <= 1:
            for task in tasks:
                sent += upload_one(task)
            return sent
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(upload_one, task) for task in tasks]
            for future in as_completed(futures):
                sent += future.result()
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
            if status in ("failed", "quarantined"):
                self.summary.add("Status", str(status))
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
    p.add_argument("--packages", required=True, help="directory with the .gzl (and optional .gzla) packages at its root")
    p.add_argument("--project", default=".", help="repository root, with gizlet.toml (default: .)")
    p.add_argument("--site", default="https://gizlet.io", help="Store site (default: https://gizlet.io)")
    p.add_argument("--timeout-minutes", type=float, default=10, help="how long to wait for the checks (default: 10)")
    p.add_argument(
        "--reuse-assets",
        action="store_true",
        help="reuse hosted [[assets]] (download = true) .gzla packs missing from --packages from the latest ready release",
    )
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
