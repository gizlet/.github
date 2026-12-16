#!/usr/bin/env python3
"""Validate `.gzl` packages and `.gzla` shared asset packs before publishing a GitHub Release.

Checks `gizlet.toml` `[[assets]]` / `[[packages]].assets` (Schema 4 & Schema 5),
`.gzla` container safety, `asset.json` (Schema 1), `CHECKSUMS` integrity,
`.gzl` Schema 4/5 `manifest.assets` consistency, cross-pack and local-slot mount
disjointness, runner local `entry` rules, and combined size/entry limits.
Standard library only.

    validate_assets.py --packages DIR --toml PATH
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import struct
import sys
import tomllib
import unicodedata
import zipfile
import zlib

MAX_ASSETS = 8
MAX_ENTRIES = 20_000
MAX_UNPACKED = 4 * 1024**3
MAX_PACKAGE_BYTES = 2 * 1024**3
MAX_WEB_PACKAGE = 512 * 1024**2
MAX_META_BYTES = 64 * 1024
MAX_CHECKSUMS_BYTES = 4 * 1024**2
WEB_TARGET = "wasm32-unknown-emscripten"

LOCAL_SIG = 0x04034B50
EOCD_SIG = 0x06054B50
UNICODE_PATH_EXTRA_ID = 0x7075
UTF8_FLAG = 1 << 11

S_IFMT = 0o170000
S_IFREG = 0o100000
S_IFLNK = 0o120000
SPECIAL_MODES = {
    0o020000: "a character device",
    0o060000: "a block device",
    0o010000: "a FIFO",
    0o140000: "a socket",
}

ASSET_KINDS = ("dir", "file")
MAX_TITLE_LEN = 80
MAX_DETECT_RULES = 4
MAX_DETECT_DIRS = 8
MAX_DETECT_FILES = 16
MAX_DETECT_EXCLUDE = 8
MAX_DETECT_EXTENSIONS = 8
MAX_DETECT_SHA256 = 16
MAX_DETECT_CHECKS = 4
MAX_DETECT_OFFSET = 1024 * 1024
MAX_DETECT_LITERAL_BYTES = 64
MAX_DETECT_EQUALS_ITEMS = 16
MAX_DETECT_HEAD_BYTES = 65536
MAX_DETECT_ZIP_ENTRIES = 8
MAX_SAFE_INT = (1 << 53) - 1

ASSET_PACK_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,31}$")
ASSET_FILE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,199}$")
LANG_TAG = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$")
SHA256_LOWER = re.compile(r"^[0-9a-f]{64}$")
DETECT_EXT = re.compile(r"^\.[a-z0-9][a-z0-9._+-]{0,15}$")
CHECKSUM_LINE = re.compile(r"^([0-9a-f]{64})  (.+?)\r?$")
DRIVE_PREFIX = re.compile(r"^[A-Za-z]:")
ASSET_JSON_ALLOWED = frozenset({"schema", "id", "name", "mount"})
ASSET_JSON_FORBIDDEN = ("version", "target", "tier")
TOML_ASSET_KEYS = frozenset({"name", "mount", "kind", "download", "required", "title", "titles", "detect"})
MANIFEST_ASSET_KEYS = frozenset({"name", "mount", "size", "sha256"})
MANIFEST_ASSET_KEYS_V5 = frozenset(
    {"name", "mount", "kind", "download", "required", "title", "titles", "detect", "size", "sha256"}
)
DETECT_DIR_KEYS = frozenset({"steam_app_id", "dirs", "files", "exclude", "root", "checks"})
DETECT_FILE_KEYS = frozenset({"extensions", "sha256", "checks"})
DETECT_CHECK_FILE_KEYS = frozenset(
    {"min_bytes", "max_bytes", "offset", "equals", "contains", "head_bytes", "zip_entries", "head_sha256"}
)
DETECT_CHECK_DIR_KEYS = DETECT_CHECK_FILE_KEYS | {"file"}


class ValidationError(Exception):
    """A validation failure reported as the workflow step's error."""


def command_escape(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def is_exact_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def has_control_chars(s: str) -> bool:
    return any(ord(c) < 0x20 or ord(c) == 0x7F for c in s)


def path_problem(name: str) -> str | None:
    if not name:
        return "is empty"
    if "\\" in name or DRIVE_PREFIX.match(name):
        return "is not a relative POSIX path"
    if has_control_chars(name):
        return "has a control character"
    trimmed = name[:-1] if name.endswith("/") else name
    if any(seg in ("", ".", "..") for seg in trimmed.split("/")):
        return "is not canonical (empty, . or .. segment)"
    return None


def is_package_path(s: str) -> bool:
    if not s or len(s) > 200 or any(ch in s for ch in ("\\", ":", "\0")):
        return False
    return all(seg not in ("", ".", "..") for seg in s.split("/"))


def is_asset_mount(s: str) -> bool:
    if s == "":
        return True
    if not is_package_path(s) or has_control_chars(s):
        return False
    first = unicodedata.normalize("NFC", s.split("/", 1)[0]).lower()
    return first != ".gizlet"


def landing_name(name: str) -> str:
    trimmed = name[:-1] if name.endswith("/") else name
    return unicodedata.normalize("NFC", trimmed).lower()


def is_asset_name(s: str) -> bool:
    return bool(ASSET_FILE_NAME.fullmatch(s)) and ".." not in s


def is_detect_path(s: object) -> bool:
    return isinstance(s, str) and is_package_path(s) and not has_control_chars(s)


def is_detect_dir_name(s: object) -> bool:
    return (
        isinstance(s, str)
        and 0 < len(s) <= 200
        and bool(s.strip())
        and not any(ch in s for ch in ("/", "\\", ":"))
        and not has_control_chars(s)
        and s not in (".", "..")
    )


def is_detect_extension(s: object) -> bool:
    return isinstance(s, str) and bool(DETECT_EXT.fullmatch(s)) and ".." not in s and not s.endswith(".")


def detect_literal(v: object, field: str) -> str:
    if not isinstance(v, str) or len(v) == 0 or len(v.encode("utf-8")) > MAX_DETECT_LITERAL_BYTES:
        raise ValidationError(
            f"gizlet.toml: {field} must be a non-empty string of at most {MAX_DETECT_LITERAL_BYTES} UTF-8 bytes."
        )
    return v


def parse_str_field(v: object, field: str, max_len: int = MAX_TITLE_LEN) -> str:
    if not isinstance(v, str) or not v.strip() or len(v) > max_len:
        raise ValidationError(f"gizlet.toml: {field} must be a non-empty string of at most {max_len} characters.")
    return v.strip()


def parse_lang_map(v: object, field: str, max_len: int = MAX_TITLE_LEN) -> dict[str, str]:
    if not isinstance(v, dict):
        raise ValidationError(f"gizlet.toml: {field} must be a table of language tags.")
    out: dict[str, str] = {}
    for k, val in v.items():
        if not isinstance(k, str) or not LANG_TAG.fullmatch(k):
            raise ValidationError(f"gizlet.toml: {field}.{k} is not a language tag.")
        out[k] = parse_str_field(val, f"{field}.{k}", max_len)
    return out


def asset_uses_schema5(decl: dict[str, object]) -> bool:
    return (
        decl.get("kind", "dir") != "dir"
        or decl.get("download", True) is False
        or decl.get("required", True) is False
        or bool(decl.get("title"))
        or bool(decl.get("titles"))
        or bool(decl.get("detect"))
    )


def is_local_mountable_asset(decl: dict[str, object]) -> bool:
    return decl.get("download", True) is False or bool(decl.get("detect"))


def mounts_overlap(a: str, b: str) -> bool:
    la = unicodedata.normalize("NFC", a).lower()
    lb = unicodedata.normalize("NFC", b).lower()
    if la == lb or la == "" or lb == "":
        return True
    return la.startswith(f"{lb}/") or lb.startswith(f"{la}/")


def canonical_json(v: object) -> str:
    return json.dumps(v, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def normalize_detect_rules(raw: object) -> object:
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
                        if ck == "head_bytes" and is_exact_int(cv) and cv == 4096 and "contains" in chk:
                            continue
                        c_out[ck] = cv
                    norm_checks.append(c_out)
                out[k] = norm_checks
                continue
            out[k] = v
        out_rules.append(out)
    return out_rules


def entry_in_local_asset(entry: str, pkg_decls: list[dict[str, object]]) -> bool:
    for decl in pkg_decls:
        if decl.get("download", True) is not False:
            continue
        mount = str(decl["mount"])
        if decl.get("kind", "dir") == "file":
            if mount != "" and entry == mount:
                return True
        elif mount == "" or entry.startswith(f"{mount}/"):
            return True
    return False


def parse_detect_check(raw: object, field: str, kind: str, rule_files: list[str]) -> dict[str, object]:
    if not isinstance(raw, dict):
        raise ValidationError(f"gizlet.toml: {field} must be a table.")
    if kind == "file" and "file" in raw:
        raise ValidationError(f'gizlet.toml: {field}.file is only allowed when kind = "dir".')
    allowed = DETECT_CHECK_DIR_KEYS if kind == "dir" else DETECT_CHECK_FILE_KEYS
    for key in raw:
        if key not in allowed:
            raise ValidationError(f"gizlet.toml: {field}.{key} is not a gizlet.toml field.")

    out: dict[str, object] = {}
    if kind == "dir":
        chk_file = raw.get("file")
        if not is_detect_path(chk_file):
            raise ValidationError(f"gizlet.toml: {field}.file must be a canonical relative path listed in files.")
        assert isinstance(chk_file, str)
        if chk_file not in rule_files:
            raise ValidationError(f"gizlet.toml: {field}.file {chk_file!r} must appear in the rule's files list.")
        out["file"] = chk_file

    has_condition = False
    if "min_bytes" in raw:
        v = raw["min_bytes"]
        if not is_exact_int(v) or v < 0 or v > MAX_SAFE_INT:
            raise ValidationError(f"gizlet.toml: {field}.min_bytes must be a non-negative integer.")
        out["min_bytes"] = v
        has_condition = True
    if "max_bytes" in raw:
        v = raw["max_bytes"]
        if not is_exact_int(v) or v < 0 or v > MAX_SAFE_INT:
            raise ValidationError(f"gizlet.toml: {field}.max_bytes must be a non-negative integer.")
        out["max_bytes"] = v
        has_condition = True
    if "min_bytes" in out and "max_bytes" in out and out["min_bytes"] > out["max_bytes"]:  # type: ignore[operator]
        raise ValidationError(
            f"gizlet.toml: {field}.min_bytes ({out['min_bytes']}) must not exceed max_bytes ({out['max_bytes']})."
        )

    if "offset" in raw or "equals" in raw:
        if "offset" not in raw or "equals" not in raw:
            raise ValidationError(f"gizlet.toml: {field}: offset and equals must be specified together.")
        off = raw["offset"]
        if not is_exact_int(off) or off < 0 or off > MAX_DETECT_OFFSET:
            raise ValidationError(f"gizlet.toml: {field}.offset must be an integer between 0 and {MAX_DETECT_OFFSET}.")
        out["offset"] = off
        eq = raw["equals"]
        if isinstance(eq, str):
            out["equals"] = detect_literal(eq, f"{field}.equals")
        elif isinstance(eq, list) and 1 <= len(eq) <= MAX_DETECT_EQUALS_ITEMS:
            seen_eq: set[str] = set()
            eq_items: list[str] = []
            for j, item in enumerate(eq):
                s = detect_literal(item, f"{field}.equals[{j}]")
                if s in seen_eq:
                    raise ValidationError(f"gizlet.toml: {field}.equals lists {s!r} twice.")
                seen_eq.add(s)
                eq_items.append(s)
            out["equals"] = eq_items
        else:
            raise ValidationError(
                f"gizlet.toml: {field}.equals must be a non-empty string or a list of 1 to {MAX_DETECT_EQUALS_ITEMS} strings."
            )
        has_condition = True

    if "head_bytes" in raw and "contains" not in raw:
        raise ValidationError(f"gizlet.toml: {field}.head_bytes requires contains.")
    if "contains" in raw:
        out["contains"] = detect_literal(raw["contains"], f"{field}.contains")
        if "head_bytes" in raw:
            hb = raw["head_bytes"]
            if not is_exact_int(hb) or hb < 1 or hb > MAX_DETECT_HEAD_BYTES:
                raise ValidationError(
                    f"gizlet.toml: {field}.head_bytes must be an integer between 1 and {MAX_DETECT_HEAD_BYTES}."
                )
            out["head_bytes"] = hb
        has_condition = True

    if "zip_entries" in raw:
        ze = raw["zip_entries"]
        if not isinstance(ze, list) or len(ze) < 1 or len(ze) > MAX_DETECT_ZIP_ENTRIES:
            raise ValidationError(
                f"gizlet.toml: {field}.zip_entries must be a list of 1 to {MAX_DETECT_ZIP_ENTRIES} canonical relative paths."
            )
        seen_ze: set[str] = set()
        ze_items: list[str] = []
        for j, item in enumerate(ze):
            if not is_detect_path(item):
                raise ValidationError(f"gizlet.toml: {field}.zip_entries[{j}] {item!r} is not a canonical relative path.")
            assert isinstance(item, str)
            if item in seen_ze:
                raise ValidationError(f"gizlet.toml: {field}.zip_entries lists {item!r} twice.")
            seen_ze.add(item)
            ze_items.append(item)
        out["zip_entries"] = ze_items
        has_condition = True

    if "head_sha256" in raw:
        hs = raw["head_sha256"]
        if not isinstance(hs, list) or len(hs) < 1 or len(hs) > MAX_DETECT_SHA256:
            raise ValidationError(
                f"gizlet.toml: {field}.head_sha256 must be a list of 1 to {MAX_DETECT_SHA256} lowercase SHA-256 hex digests."
            )
        seen_hs: set[str] = set()
        hs_items: list[str] = []
        for j, item in enumerate(hs):
            if not isinstance(item, str) or not SHA256_LOWER.fullmatch(item):
                raise ValidationError(f"gizlet.toml: {field}.head_sha256[{j}] must be 64 lowercase hex characters.")
            if item in seen_hs:
                raise ValidationError(f"gizlet.toml: {field}.head_sha256 lists {item} twice.")
            seen_hs.add(item)
            hs_items.append(item)
        out["head_sha256"] = hs_items
        has_condition = True

    if not has_condition:
        raise ValidationError(
            f"gizlet.toml: {field} must specify at least one condition (min_bytes/max_bytes, offset+equals, contains, zip_entries, or head_sha256)."
        )
    return out


def parse_detect_rules(raw: object, field: str, kind: str) -> list[dict[str, object]]:
    if not isinstance(raw, list) or len(raw) > MAX_DETECT_RULES:
        raise ValidationError(f"gizlet.toml: {field} must be a list of at most {MAX_DETECT_RULES}.")
    rules: list[dict[str, object]] = []
    for i, entry in enumerate(raw):
        rf = f"{field}[{i}]"
        if not isinstance(entry, dict):
            raise ValidationError(f"gizlet.toml: {rf} must be a table.")

        if kind == "dir":
            for bad in ("extensions", "sha256"):
                if bad in entry:
                    raise ValidationError(f'gizlet.toml: {rf}.{bad} is only allowed when kind = "file".')
            for key in entry:
                if key not in DETECT_DIR_KEYS:
                    raise ValidationError(f"gizlet.toml: {rf}.{key} is not a gizlet.toml field.")

            raw_files = entry.get("files")
            if not isinstance(raw_files, list) or len(raw_files) < 1 or len(raw_files) > MAX_DETECT_FILES:
                raise ValidationError(
                    f"gizlet.toml: {rf}.files must be a list of 1 to {MAX_DETECT_FILES} canonical relative paths."
                )
            seen_files: set[str] = set()
            files: list[str] = []
            for j, item in enumerate(raw_files):
                if not is_detect_path(item):
                    raise ValidationError(f"gizlet.toml: {rf}.files[{j}] {item!r} is not a canonical relative path.")
                assert isinstance(item, str)
                if item in seen_files:
                    raise ValidationError(f"gizlet.toml: {rf}.files lists {item!r} twice.")
                seen_files.add(item)
                files.append(item)

            rule: dict[str, object] = {"files": files}

            if "steam_app_id" in entry:
                sid = entry["steam_app_id"]
                if not is_exact_int(sid) or sid < 1 or sid > MAX_SAFE_INT:
                    raise ValidationError(f"gizlet.toml: {rf}.steam_app_id must be a positive integer.")
                rule["steam_app_id"] = sid

            if "dirs" in entry:
                raw_dirs = entry["dirs"]
                if not isinstance(raw_dirs, list) or len(raw_dirs) > MAX_DETECT_DIRS:
                    raise ValidationError(f"gizlet.toml: {rf}.dirs must be a list of at most {MAX_DETECT_DIRS}.")
                seen_dirs: set[str] = set()
                dirs: list[str] = []
                for j, item in enumerate(raw_dirs):
                    if not is_detect_dir_name(item):
                        raise ValidationError(
                            f"gizlet.toml: {rf}.dirs[{j}] {item!r} must be a single-segment directory name."
                        )
                    assert isinstance(item, str)
                    if item in seen_dirs:
                        raise ValidationError(f"gizlet.toml: {rf}.dirs lists {item!r} twice.")
                    seen_dirs.add(item)
                    dirs.append(item)
                if dirs:
                    rule["dirs"] = dirs

            if "exclude" in entry:
                raw_exc = entry["exclude"]
                if not isinstance(raw_exc, list) or len(raw_exc) > MAX_DETECT_EXCLUDE:
                    raise ValidationError(f"gizlet.toml: {rf}.exclude must be a list of at most {MAX_DETECT_EXCLUDE}.")
                seen_exc: set[str] = set()
                exclude: list[str] = []
                for j, item in enumerate(raw_exc):
                    if not is_detect_path(item):
                        raise ValidationError(
                            f"gizlet.toml: {rf}.exclude[{j}] {item!r} is not a canonical relative path."
                        )
                    assert isinstance(item, str)
                    if item in seen_exc:
                        raise ValidationError(f"gizlet.toml: {rf}.exclude lists {item!r} twice.")
                    seen_exc.add(item)
                    exclude.append(item)
                if exclude:
                    rule["exclude"] = exclude

            if "root" in entry:
                root = entry["root"]
                if not isinstance(root, str) or (root != "" and not is_detect_path(root)):
                    raise ValidationError(
                        f"gizlet.toml: {rf}.root {root!r} must be empty or a canonical relative path."
                    )
                if root != "":
                    rule["root"] = root

            if "checks" in entry:
                raw_checks = entry["checks"]
                if not isinstance(raw_checks, list) or len(raw_checks) > MAX_DETECT_CHECKS:
                    raise ValidationError(f"gizlet.toml: {rf}.checks must be a list of at most {MAX_DETECT_CHECKS}.")
                checks = [parse_detect_check(c, f"{rf}.checks[{j}]", "dir", files) for j, c in enumerate(raw_checks)]
                if checks:
                    rule["checks"] = checks

            rules.append(rule)
            continue

        for bad in ("steam_app_id", "dirs", "files", "exclude", "root"):
            if bad in entry:
                raise ValidationError(f'gizlet.toml: {rf}.{bad} is only allowed when kind = "dir".')
        for key in entry:
            if key not in DETECT_FILE_KEYS:
                raise ValidationError(f"gizlet.toml: {rf}.{key} is not a gizlet.toml field.")

        raw_exts = entry.get("extensions")
        if not isinstance(raw_exts, list) or len(raw_exts) < 1 or len(raw_exts) > MAX_DETECT_EXTENSIONS:
            raise ValidationError(
                f"gizlet.toml: {rf}.extensions must be a list of 1 to {MAX_DETECT_EXTENSIONS} lowercase dot-prefixed extensions."
            )
        seen_exts: set[str] = set()
        extensions: list[str] = []
        for j, item in enumerate(raw_exts):
            if not is_detect_extension(item):
                raise ValidationError(
                    f'gizlet.toml: {rf}.extensions[{j}] {item!r} must be a lowercase dot-prefixed extension such as ".gba".'
                )
            assert isinstance(item, str)
            if item in seen_exts:
                raise ValidationError(f"gizlet.toml: {rf}.extensions lists {item!r} twice.")
            seen_exts.add(item)
            extensions.append(item)

        rule = {"extensions": extensions}

        if "sha256" in entry:
            raw_sha = entry["sha256"]
            if not isinstance(raw_sha, list) or len(raw_sha) > MAX_DETECT_SHA256:
                raise ValidationError(f"gizlet.toml: {rf}.sha256 must be a list of at most {MAX_DETECT_SHA256}.")
            seen_sha: set[str] = set()
            shas: list[str] = []
            for j, item in enumerate(raw_sha):
                if not isinstance(item, str) or not SHA256_LOWER.fullmatch(item):
                    raise ValidationError(f"gizlet.toml: {rf}.sha256[{j}] must be 64 lowercase hex characters.")
                if item in seen_sha:
                    raise ValidationError(f"gizlet.toml: {rf}.sha256 lists {item} twice.")
                seen_sha.add(item)
                shas.append(item)
            if shas:
                rule["sha256"] = shas

        if "checks" in entry:
            raw_checks = entry["checks"]
            if not isinstance(raw_checks, list) or len(raw_checks) > MAX_DETECT_CHECKS:
                raise ValidationError(f"gizlet.toml: {rf}.checks must be a list of at most {MAX_DETECT_CHECKS}.")
            checks = [parse_detect_check(c, f"{rf}.checks[{j}]", "file", []) for j, c in enumerate(raw_checks)]
            if checks:
                rule["checks"] = checks

        rules.append(rule)
    return rules


def extra_ids(extra: bytes) -> list[int] | None:
    ids: list[int] = []
    pos = 0
    end = len(extra)
    while pos + 4 <= end:
        hid, size = struct.unpack_from("<HH", extra, pos)
        pos += 4 + size
        if pos > end:
            return None
        ids.append(hid)
    return ids if pos == end else None


def add_ancestors(land: str, ancestors: set[str]) -> None:
    slash = land.find("/")
    while slash > 0:
        ancestors.add(land[:slash])
        slash = land.find("/", slash + 1)


def ancestor_file_collision(
    land: str, occupied: dict[str, tuple[str, bool, str]]
) -> tuple[str, str] | None:
    slash = land.find("/")
    while slash > 0:
        prefix = land[:slash]
        hit = occupied.get(prefix)
        if hit is not None and not hit[1]:
            return hit[0], hit[2]
        slash = land.find("/", slash + 1)
    return None


def check_eocd_no_zip64(path: Path) -> None:
    file_size = path.stat().st_size
    if file_size < 22:
        raise ValidationError(f"{path.name}: is not a ZIP archive.")
    tail_len = min(file_size, 22 + 0xFFFF)
    with path.open("rb") as f:
        f.seek(file_size - tail_len)
        tail = f.read(tail_len)
    eocd_pos = -1
    for i in range(len(tail) - 22, -1, -1):
        if (
            struct.unpack_from("<I", tail, i)[0] == EOCD_SIG
            and i + 22 + struct.unpack_from("<H", tail, i + 20)[0] == len(tail)
        ):
            eocd_pos = i
            break
    if eocd_pos < 0:
        raise ValidationError(f"{path.name}: is not a ZIP archive.")
    disk, cd_disk, count_disk, count, dir_size, dir_offset = struct.unpack_from("<HHHHII", tail, eocd_pos + 4)
    if disk != 0 or cd_disk != 0 or count_disk != count:
        raise ValidationError(f"{path.name}: spans several disks.")
    if count == 0xFFFF or dir_size == 0xFFFFFFFF or dir_offset == 0xFFFFFFFF:
        raise ValidationError(f"{path.name}: uses ZIP64, which is not supported.")
    if count > MAX_ENTRIES:
        raise ValidationError(f"{path.name}: has more than {MAX_ENTRIES} files.")


def check_local_headers(path: Path, infos: list[zipfile.ZipInfo]) -> None:
    with path.open("rb") as f:
        for info in sorted(infos, key=lambda item: item.header_offset):
            f.seek(info.header_offset)
            lfh = f.read(30)
            if len(lfh) < 30 or struct.unpack_from("<I", lfh, 0)[0] != LOCAL_SIG:
                raise ValidationError(f"{path.name}: has a damaged local header for {info.filename!r}.")
            name_len, extra_len = struct.unpack_from("<HH", lfh, 26)
            raw_name = f.read(name_len)
            raw_extra = f.read(extra_len)
            if len(raw_name) != name_len or len(raw_extra) != extra_len:
                raise ValidationError(f"{path.name}: has a truncated local header for {info.filename!r}.")
            expected_raw = info.filename.encode("utf-8" if (info.flag_bits & UTF8_FLAG) else "cp437")
            if raw_name != expected_raw:
                raise ValidationError(f"{path.name}: local header name disagrees with central directory for {info.filename!r}.")
            ids = extra_ids(raw_extra)
            if ids is None:
                raise ValidationError(f"{path.name}: has a damaged local extra field for {info.filename!r}.")
            if UNICODE_PATH_EXTRA_ID in ids:
                raise ValidationError(
                    f"{path.name}: has a local header for {info.filename!r} with an extra field that renames it (Unicode Path)."
                )


def read_capped_entry(z: zipfile.ZipFile, info: zipfile.ZipInfo, limit: int, label: str) -> bytes:
    if info.file_size > limit:
        raise ValidationError(f"{label} is larger than {limit} bytes.")
    with z.open(info, "r") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValidationError(f"{label} is larger than {limit} bytes.")
    return raw


def sha256_file(path: Path) -> tuple[int, str]:
    h = hashlib.sha256()
    size = 0
    with path.open("rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
            size += len(chunk)
    return size, h.hexdigest()


@dataclass
class CheckedAssetPack:
    file: str
    name: str
    mount: str
    size: int
    sha256: str
    entries: int
    unpacked: int
    mounted: dict[str, tuple[str, bool]]
    regular_paths: set[str]


@dataclass
class PackageDecl:
    assets: list[str]
    entry: str | None = None
    runner: str | None = None
    payload: str | None = None


def parse_toml_assets(
    toml_path: Path,
) -> tuple[str, str, list[dict[str, object]], dict[tuple[str, str], PackageDecl]]:
    try:
        raw = toml_path.read_text(encoding="utf-8")
    except OSError as e:
        raise ValidationError(f"Could not read {toml_path}: {e}") from None
    try:
        doc = tomllib.loads(raw)
    except tomllib.TOMLDecodeError as e:
        raise ValidationError(f"gizlet.toml is not valid TOML: {e}") from None

    app_id = doc.get("id")
    if not isinstance(app_id, str) or not app_id.strip():
        raise ValidationError("gizlet.toml is missing a valid top-level id.")
    app_id = app_id.strip()

    kind = doc.get("kind", "app")
    if kind not in ("app", "service", "runtime"):
        raise ValidationError(f"gizlet.toml has invalid kind {kind!r}.")

    declared_assets: list[dict[str, object]] = []
    declared_by_name: dict[str, dict[str, object]] = {}
    if "assets" in doc:
        if kind == "runtime":
            raise ValidationError("gizlet.toml: a runtime cannot declare [[assets]].")
        raw_assets = doc["assets"]
        if not isinstance(raw_assets, list) or len(raw_assets) > MAX_ASSETS:
            raise ValidationError(f"gizlet.toml: [[assets]] must list at most {MAX_ASSETS} asset packs.")
        for i, item in enumerate(raw_assets):
            field = f"assets[{i}]"
            if not isinstance(item, dict):
                raise ValidationError(f"gizlet.toml: {field} must be a table.")
            for key in item:
                if key not in TOML_ASSET_KEYS:
                    raise ValidationError(f"gizlet.toml: {field}.{key} is not a valid [[assets]] field.")
            name = item.get("name")
            if not isinstance(name, str) or not ASSET_PACK_NAME.fullmatch(name):
                raise ValidationError(
                    f"gizlet.toml: {field}.name {name!r} must match ^[a-z0-9][a-z0-9._-]{{0,31}}$."
                )
            if name in declared_by_name:
                raise ValidationError(f"gizlet.toml: {field}.name {name!r} is listed twice.")

            asset_kind = item.get("kind", "dir")
            if not isinstance(asset_kind, str) or asset_kind not in ASSET_KINDS:
                raise ValidationError(f"gizlet.toml: {field}.kind must be {' or '.join(ASSET_KINDS)}.")

            download = item.get("download", True)
            if not isinstance(download, bool):
                raise ValidationError(f"gizlet.toml: {field}.download must be true or false.")

            required = item.get("required", True)
            if not isinstance(required, bool):
                raise ValidationError(f"gizlet.toml: {field}.required must be true or false.")

            mount = item.get("mount", "")
            if not isinstance(mount, str) or not is_asset_mount(mount):
                raise ValidationError(
                    f"gizlet.toml: {field}.mount {mount!r} must be empty or a canonical relative POSIX path outside .gizlet/."
                )
            if asset_kind == "file" and mount == "":
                raise ValidationError(f'gizlet.toml: {field}.mount must be a non-empty relative path when kind = "file".')
            if asset_kind == "file" and download:
                raise ValidationError(
                    f'gizlet.toml: {field}: kind = "file" requires download = false '
                    '(hosted .gzla packs are directory archives; use kind = "dir" for hosted files).'
                )

            title: str | None = None
            if "title" in item:
                title = parse_str_field(item["title"], f"{field}.title", MAX_TITLE_LEN)
            titles: dict[str, str] = {}
            if "titles" in item:
                titles = parse_lang_map(item["titles"], f"{field}.titles", MAX_TITLE_LEN)
            detect: list[dict[str, object]] = []
            if "detect" in item:
                detect = parse_detect_rules(item["detect"], f"{field}.detect", asset_kind)

            file_name = ""
            if download:
                file_name = f"{app_id}-assets-{name}.gzla"
                if not is_asset_name(file_name):
                    raise ValidationError(f"gizlet.toml: {field}: the asset pack name {file_name} is too long.")

            decl: dict[str, object] = {
                "name": name,
                "mount": mount,
                "file": file_name,
                "kind": asset_kind,
                "download": download,
                "required": required,
                "title": title,
                "titles": titles,
                "detect": detect,
            }
            declared_assets.append(decl)
            declared_by_name[name] = decl

    raw_packages = doc.get("packages")
    if not isinstance(raw_packages, list) or not raw_packages:
        raise ValidationError("gizlet.toml must list at least one [[packages]] entry.")
    pkg_specs: dict[tuple[str, str], PackageDecl] = {}
    referenced_assets: set[str] = set()
    for i, pkg in enumerate(raw_packages):
        if not isinstance(pkg, dict):
            raise ValidationError(f"gizlet.toml: packages[{i}] must be a table.")
        target = pkg.get("target")
        tier = pkg.get("tier")
        if not isinstance(target, str) or not target or tier not in ("lite", "full"):
            raise ValidationError(f"gizlet.toml: packages[{i}] must declare valid target and tier.")
        pair = (target, tier)
        if pair in pkg_specs:
            raise ValidationError(f"gizlet.toml: packages[{i}] lists {target} ({tier}) twice.")

        entry: str | None = None
        if "entry" in pkg:
            raw_entry = pkg["entry"]
            if not isinstance(raw_entry, str) or not is_package_path(raw_entry):
                raise ValidationError(
                    f"gizlet.toml: packages[{i}].entry {raw_entry!r} is not a canonical path inside the package."
                )
            entry = raw_entry
        elif kind != "runtime":
            raise ValidationError(f"gizlet.toml: packages[{i}].entry is required for {kind} packages.")

        runner: str | None = None
        if "runner" in pkg:
            if kind != "app":
                raise ValidationError(f"gizlet.toml: packages[{i}].runner is only for apps.")
            raw_runner = pkg["runner"]
            if not isinstance(raw_runner, str) or not raw_runner.strip():
                raise ValidationError(f"gizlet.toml: packages[{i}].runner must be a non-empty source key.")
            runner = raw_runner.strip()

        payload: str | None = None
        if "payload" in pkg:
            if kind != "app":
                raise ValidationError(f"gizlet.toml: packages[{i}].payload is only for apps.")
            if runner is None:
                raise ValidationError(f"gizlet.toml: packages[{i}].payload requires runner.")
            raw_payload = pkg["payload"]
            if not isinstance(raw_payload, str) or not is_package_path(raw_payload):
                raise ValidationError(
                    f"gizlet.toml: packages[{i}].payload {raw_payload!r} is not a canonical path inside the package."
                )
            payload = raw_payload

        refs: list[str] = []
        if "assets" in pkg:
            if kind == "runtime":
                raise ValidationError(f"gizlet.toml: packages[{i}].assets is not allowed for runtimes.")
            raw_refs = pkg["assets"]
            if not isinstance(raw_refs, list) or len(raw_refs) > MAX_ASSETS:
                raise ValidationError(f"gizlet.toml: packages[{i}].assets must list at most {MAX_ASSETS} names.")
            seen_refs: set[str] = set()
            for j, ref in enumerate(raw_refs):
                if not isinstance(ref, str) or ref not in declared_by_name:
                    raise ValidationError(
                        f"gizlet.toml: packages[{i}].assets[{j}] {ref!r} is not declared in [[assets]]."
                    )
                if ref in seen_refs:
                    raise ValidationError(f"gizlet.toml: packages[{i}].assets lists {ref!r} twice.")
                seen_refs.add(ref)
                referenced_assets.add(ref)
                refs.append(ref)

            local_mountable = [declared_by_name[n] for n in refs if is_local_mountable_asset(declared_by_name[n])]
            for a_idx, slot_a in enumerate(local_mountable):
                for slot_b in local_mountable[a_idx + 1 :]:
                    if mounts_overlap(str(slot_a["mount"]), str(slot_b["mount"])):
                        raise ValidationError(
                            f"gizlet.toml: packages[{i}].assets: locally mountable slots "
                            f"{slot_a['name']!r} (mount {slot_a['mount']!r}) and "
                            f"{slot_b['name']!r} (mount {slot_b['mount']!r}) have overlapping mount paths."
                        )

        pkg_specs[pair] = PackageDecl(assets=refs, entry=entry, runner=runner, payload=payload)

    unreferenced = [str(a["name"]) for a in declared_assets if str(a["name"]) not in referenced_assets]
    if unreferenced:
        raise ValidationError(
            f"gizlet.toml: [[assets]] {', '.join(unreferenced)} not referenced by any [[packages]] entry."
        )
    return app_id, kind, declared_assets, pkg_specs


def check_asset_pack(path: Path, app_id: str, decl: dict[str, object]) -> CheckedAssetPack:
    size, digest = sha256_file(path)
    if size < 1 or size > MAX_PACKAGE_BYTES:
        raise ValidationError(f"{path.name}: size {size} bytes is outside the 1..{MAX_PACKAGE_BYTES} byte limit.")
    check_eocd_no_zip64(path)

    try:
        with zipfile.ZipFile(path) as z:
            infos = z.infolist()
            if len(infos) > MAX_ENTRIES:
                raise ValidationError(f"{path.name}: has more than {MAX_ENTRIES} files.")

            by_name: dict[str, zipfile.ZipInfo] = {}
            landed: dict[str, str] = {}
            regular_entries: dict[str, zipfile.ZipInfo] = {}
            unpacked = 0
            for info in infos:
                name = info.filename
                if info.file_size >= 0xFFFFFFFF or info.compress_size >= 0xFFFFFFFF or info.header_offset >= 0xFFFFFFFF:
                    raise ValidationError(f"{path.name}: uses ZIP64, which is not supported.")
                ids = extra_ids(info.extra)
                if ids is None:
                    raise ValidationError(f"{path.name}: has a damaged extra field for {name!r}.")
                if UNICODE_PATH_EXTRA_ID in ids:
                    raise ValidationError(
                        f"{path.name}: has an extra field that renames {name!r} (Unicode Path)."
                    )
                if any(ord(c) >= 0x80 for c in name) and not (info.flag_bits & UTF8_FLAG):
                    raise ValidationError(f"{path.name}: has non-ASCII name {name!r} without the UTF-8 flag.")
                prob = path_problem(name)
                if prob:
                    raise ValidationError(f"{path.name}: has unsafe path {name!r}: it {prob}.")
                land = landing_name(name)
                if land in landed:
                    other = landed[land]
                    if other == name:
                        raise ValidationError(f"{path.name}: lists {name!r} twice.")
                    raise ValidationError(f"{path.name}: has {name!r} and {other!r}, which extract to the same place.")
                landed[land] = name
                by_name[name] = info

                if land == "manifest.json" or land.endswith("/manifest.json"):
                    raise ValidationError(f"{path.name}: contains forbidden manifest.json at {name!r}.")
                if land == ".gizlet" or land.startswith(".gizlet/"):
                    raise ValidationError(f"{path.name}: writes to reserved .gizlet/ directory at {name!r}.")
                if info.flag_bits & 1:
                    raise ValidationError(f"{path.name}: has encrypted file {name!r}.")
                if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                    raise ValidationError(
                        f"{path.name}: uses unsupported compression method {info.compress_type} for {name!r}."
                    )
                unpacked += info.file_size
                if info.create_system == 3:
                    mode = info.external_attr >> 16
                    ftype = mode & S_IFMT
                    if ftype == S_IFLNK:
                        raise ValidationError(f"{path.name}: has a symbolic link {name!r}.")
                    if ftype in SPECIAL_MODES:
                        raise ValidationError(f"{path.name}: has {SPECIAL_MODES[ftype]} {name!r}.")
                    if mode & 0o6000:
                        raise ValidationError(f"{path.name}: has a setuid or setgid file {name!r}.")
                if not name.endswith("/"):
                    regular_entries[name] = info

            if unpacked > MAX_UNPACKED:
                raise ValidationError(f"{path.name}: unpacks to more than 4 GiB.")
            check_local_headers(path, infos)

            asset_info = by_name.get("asset.json")
            if asset_info is None or asset_info.is_dir():
                raise ValidationError(f"{path.name}: has no asset.json at its root.")
            asset_raw = read_capped_entry(z, asset_info, MAX_META_BYTES, f"{path.name}: asset.json")
            try:
                asset_doc = json.loads(asset_raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as e:
                raise ValidationError(f"{path.name}: asset.json is not valid UTF-8 JSON ({e}).") from None
            if not isinstance(asset_doc, dict):
                raise ValidationError(f"{path.name}: asset.json is not a JSON object.")
            for forbidden in ASSET_JSON_FORBIDDEN:
                if forbidden in asset_doc:
                    raise ValidationError(f"{path.name}: asset.json must not contain {forbidden}.")
            for field in asset_doc:
                if field not in ASSET_JSON_ALLOWED:
                    raise ValidationError(f"{path.name}: asset.json has unexpected field {field!r}.")
            if not is_exact_int(asset_doc.get("schema")) or asset_doc.get("schema") != 1:
                raise ValidationError(
                    f"{path.name}: asset.json has schema {asset_doc.get('schema')!r}; only 1 is supported."
                )
            if asset_doc.get("id") != app_id:
                raise ValidationError(
                    f"{path.name}: asset.json has id {asset_doc.get('id')!r}, gizlet.toml says {app_id!r}."
                )
            if asset_doc.get("name") != decl["name"]:
                raise ValidationError(
                    f"{path.name}: asset.json has name {asset_doc.get('name')!r}, expected {decl['name']!r}."
                )
            doc_mount = asset_doc.get("mount", "")
            if not isinstance(doc_mount, str) or doc_mount != decl["mount"]:
                raise ValidationError(
                    f"{path.name}: asset.json has mount {doc_mount!r}, gizlet.toml says {decl['mount']!r}."
                )

            checksums_info = by_name.get("CHECKSUMS")
            if checksums_info is None or checksums_info.is_dir():
                raise ValidationError(f"{path.name}: has no CHECKSUMS at its root.")
            checksums_raw = read_capped_entry(z, checksums_info, MAX_CHECKSUMS_BYTES, f"{path.name}: CHECKSUMS")
            try:
                checksums_text = checksums_raw.decode("utf-8")
            except UnicodeDecodeError:
                raise ValidationError(f"{path.name}: CHECKSUMS is not valid UTF-8.") from None

            checksums: dict[str, str] = {}
            for line in checksums_text.split("\n"):
                if not line or line == "\r":
                    continue
                m = CHECKSUM_LINE.fullmatch(line)
                if not m:
                    raise ValidationError(f"{path.name}: has a malformed CHECKSUMS line {line!r}.")
                entry_sha, entry_path = m.group(1), m.group(2)
                if entry_path in checksums:
                    raise ValidationError(f"{path.name}: CHECKSUMS lists {entry_path!r} twice.")
                checksums[entry_path] = entry_sha

            expected_files = {p for p in regular_entries if p != "CHECKSUMS"}
            missing_in_checksums = sorted(expected_files - checksums.keys())
            if missing_in_checksums:
                raise ValidationError(f"{path.name}: CHECKSUMS is missing {missing_in_checksums[0]!r}.")
            extra_in_checksums = sorted(checksums.keys() - expected_files)
            if extra_in_checksums:
                raise ValidationError(f"{path.name}: CHECKSUMS lists missing file {extra_in_checksums[0]!r}.")

            for entry_path, expected_sha in checksums.items():
                info = regular_entries[entry_path]
                h = hashlib.sha256()
                actual_size = 0
                with z.open(info, "r") as stream:
                    while chunk := stream.read(1 << 20):
                        actual_size += len(chunk)
                        if actual_size > info.file_size:
                            raise ValidationError(
                                f"{path.name}: {entry_path!r} inflates past its declared size ({info.file_size} bytes)."
                            )
                        h.update(chunk)
                if actual_size != info.file_size:
                    raise ValidationError(
                        f"{path.name}: {entry_path!r} inflated to {actual_size} bytes, expected {info.file_size}."
                    )
                if h.hexdigest() != expected_sha:
                    raise ValidationError(f"{path.name}: CHECKSUMS mismatch for {entry_path!r}.")

            prefix = f"{decl['mount']}/" if decl["mount"] else ""
            mounted: dict[str, tuple[str, bool]] = {}
            regular_paths: set[str] = set()
            internal_occupied: dict[str, tuple[str, bool, str]] = {}
            internal_ancestors: set[str] = set()
            for info in infos:
                if info.filename in ("asset.json", "CHECKSUMS"):
                    continue
                mounted_path = f"{prefix}{info.filename}"
                land = landing_name(mounted_path)
                if land == ".gizlet" or land.startswith(".gizlet/") or land == "manifest.json":
                    raise ValidationError(f"{path.name}: mounts onto reserved path {mounted_path!r}.")
                is_dir = info.filename.endswith("/")
                anc_hit = ancestor_file_collision(land, internal_occupied)
                if anc_hit is not None:
                    raise ValidationError(
                        f"{path.name}: path {mounted_path!r} collides with file {anc_hit[0]!r}."
                    )
                if not is_dir and land in internal_ancestors:
                    raise ValidationError(
                        f"{path.name}: file {mounted_path!r} collides with a directory at the same path."
                    )
                internal_occupied[land] = (mounted_path, is_dir, path.name)
                add_ancestors(land, internal_ancestors)
                mounted[land] = (mounted_path, is_dir)
                if not is_dir:
                    if info.create_system != 3 or ((info.external_attr >> 16) & S_IFMT) in (0, S_IFREG):
                        regular_paths.add(mounted_path)
    except ValidationError:
        raise
    except (zipfile.BadZipFile, zlib.error, KeyError, NotImplementedError, OSError, ValueError) as e:
        raise ValidationError(f"{path.name}: invalid ZIP archive ({e}).") from None

    return CheckedAssetPack(
        file=path.name,
        name=str(decl["name"]),
        mount=str(decl["mount"]),
        size=size,
        sha256=digest,
        entries=len(infos),
        unpacked=unpacked,
        mounted=mounted,
        regular_paths=regular_paths,
    )


def read_gzl_summary(path: Path) -> tuple[dict, list[zipfile.ZipInfo], int, int]:
    size = path.stat().st_size
    try:
        with zipfile.ZipFile(path) as z:
            infos = z.infolist()
            manifest_infos = [i for i in infos if i.filename == "manifest.json" and not i.is_dir()]
            if len(manifest_infos) != 1:
                raise ValidationError(
                    f"{path.name}: "
                    + ("has no manifest.json at its root." if not manifest_infos else "has manifest.json twice.")
                )
            raw = read_capped_entry(z, manifest_infos[0], MAX_META_BYTES, f"{path.name}: manifest.json")
            manifest = json.loads(raw.decode("utf-8"))
            if not isinstance(manifest, dict):
                raise ValidationError(f"{path.name}: manifest.json is not a JSON object.")
            unpacked = sum(i.file_size for i in infos)
    except ValidationError:
        raise
    except (zipfile.BadZipFile, zlib.error, KeyError, NotImplementedError, OSError, UnicodeDecodeError, ValueError) as e:
        raise ValidationError(f"{path.name}: could not read manifest.json ({e}).") from None
    return manifest, infos, size, unpacked


def check_disjoint_paths(
    gzl_name: str,
    gzl_infos: list[zipfile.ZipInfo],
    packs: list[CheckedAssetPack],
    local_only_assets: list[dict[str, object]] | None = None,
) -> None:
    occupied: dict[str, tuple[str, bool, str]] = {}
    occupied_ancestors: set[str] = set()
    for info in gzl_infos:
        land = landing_name(info.filename)
        is_dir = info.filename.endswith("/")
        if land not in occupied or not is_dir:
            occupied[land] = (info.filename, is_dir, gzl_name)
        add_ancestors(land, occupied_ancestors)

    for pack in packs:
        for land, (mounted_path, is_dir) in pack.mounted.items():
            hit = occupied.get(land)
            if hit is not None and (not hit[1] or not is_dir):
                raise ValidationError(
                    f"{gzl_name}: path {mounted_path!r} from {pack.file} collides with {hit[2]}."
                )
            anc_hit = ancestor_file_collision(land, occupied)
            if anc_hit is not None:
                raise ValidationError(
                    f"{gzl_name}: path {mounted_path!r} from {pack.file} collides with file {anc_hit[0]!r} from {anc_hit[1]}."
                )
            if not is_dir and land in occupied_ancestors:
                raise ValidationError(
                    f"{gzl_name}: file {mounted_path!r} from {pack.file} collides with a directory at the same path."
                )
            if hit is None or not is_dir:
                occupied[land] = (mounted_path, is_dir, pack.file)
            add_ancestors(land, occupied_ancestors)

    # Non-empty mount paths of download = false slots cannot collide with code package or hosted
    # asset paths; mount = "" overlays cleanly at root as a read-only lowerdir.
    for decl in local_only_assets or []:
        mount = str(decl["mount"])
        if mount == "":
            continue
        aname = str(decl["name"])
        land = landing_name(mount)
        hit = occupied.get(land)
        if hit is not None:
            raise ValidationError(
                f"{gzl_name}: local asset slot {aname!r} mount {mount!r} collides with {hit[0]!r} from {hit[2]}."
            )
        anc_hit = ancestor_file_collision(land, occupied)
        if anc_hit is not None:
            raise ValidationError(
                f"{gzl_name}: local asset slot {aname!r} mount {mount!r} collides with file {anc_hit[0]!r} from {anc_hit[1]}."
            )
        if land in occupied_ancestors:
            raise ValidationError(
                f"{gzl_name}: local asset slot {aname!r} mount {mount!r} collides with entries under the same path."
            )
        occupied[land] = (mount, decl.get("kind", "dir") == "dir", f"local asset {aname}")
        add_ancestors(land, occupied_ancestors)


def _is_regular_zip_entry(info: zipfile.ZipInfo) -> bool:
    if info.filename.endswith("/"):
        return False
    if info.create_system != 3:
        return True
    return ((info.external_attr >> 16) & S_IFMT) in (0, S_IFREG)


def check_package_entry(
    gzl_name: str,
    kind: str,
    target: str,
    pkg_decl: PackageDecl,
    manifest: dict,
    gzl_infos: list[zipfile.ZipInfo],
    packs: list[CheckedAssetPack],
    pkg_decls: list[dict[str, object]],
) -> None:
    if manifest.get("entry") != pkg_decl.entry:
        raise ValidationError(
            f"{gzl_name}: manifest.json has entry {manifest.get('entry')!r}, gizlet.toml says {pkg_decl.entry!r}."
        )
    if manifest.get("runner") != pkg_decl.runner:
        raise ValidationError(
            f"{gzl_name}: manifest.json has runner {manifest.get('runner')!r}, gizlet.toml says {pkg_decl.runner!r}."
        )
    if manifest.get("payload") != pkg_decl.payload:
        raise ValidationError(
            f"{gzl_name}: manifest.json has payload {manifest.get('payload')!r}, gizlet.toml says {pkg_decl.payload!r}."
        )

    if kind == "runtime":
        return

    entry = pkg_decl.entry
    gzl_by_name = {info.filename: info for info in gzl_infos}
    if target == WEB_TARGET:
        if not entry or entry not in gzl_by_name or not _is_regular_zip_entry(gzl_by_name[entry]):
            raise ValidationError(f"{gzl_name}: has no entry file {entry!r}.")
        return

    if kind == "app" and pkg_decl.runner:
        if pkg_decl.payload:
            return
        if not entry:
            raise ValidationError(f'{gzl_name}: has no entry file "".')
        if entry in gzl_by_name:
            if not _is_regular_zip_entry(gzl_by_name[entry]):
                raise ValidationError(f"{gzl_name}: entry {entry!r} is not a regular file.")
            return
        asset_regular_paths: set[str] = set()
        for pack in packs:
            asset_regular_paths.update(pack.regular_paths)
        if entry in asset_regular_paths or entry_in_local_asset(entry, pkg_decls):
            return
        raise ValidationError(f"{gzl_name}: has no entry file {entry!r}.")

    if not entry or entry not in gzl_by_name or not _is_regular_zip_entry(gzl_by_name[entry]):
        raise ValidationError(f"{gzl_name}: has no entry file {entry!r}.")


def validate_release(packages_dir: Path, toml_path: Path) -> None:
    app_id, kind, declared_assets, pkg_specs = parse_toml_assets(toml_path)
    gzl_files = sorted(p for p in packages_dir.glob("*.gzl") if p.is_file())
    gzla_files = sorted(p for p in packages_dir.glob("*.gzla") if p.is_file())

    if not gzl_files:
        raise ValidationError(f"The release artifact contains no .gzl files ({packages_dir}).")

    if not declared_assets:
        if gzla_files:
            names = ", ".join(p.name for p in gzla_files)
            raise ValidationError(f"Unexpected .gzla asset pack(s) ({names}), but gizlet.toml declares no [[assets]].")
        for gzl in gzl_files:
            manifest, _, _, _ = read_gzl_summary(gzl)
            schema = manifest.get("schema")
            if is_exact_int(schema) and schema in (4, 5):
                raise ValidationError(
                    f"{gzl.name}: manifest.json has schema {schema}, which requires non-empty [[assets]] in gizlet.toml."
                )
            if manifest.get("assets") not in (None, []):
                raise ValidationError(
                    f"{gzl.name}: manifest.json lists assets, but gizlet.toml declares no [[assets]]."
                )
        return

    decl_by_name = {str(a["name"]): a for a in declared_assets}
    hosted_assets = [a for a in declared_assets if a["download"]]
    local_only_declared = [a for a in declared_assets if not a["download"]]

    expected_by_file = {str(a["file"]): a for a in hosted_assets}
    actual_by_file = {p.name: p for p in gzla_files}
    missing_files = sorted(expected_by_file.keys() - actual_by_file.keys())
    if missing_files:
        raise ValidationError(
            "The release artifact is missing expected .gzla shared asset pack(s): " + ", ".join(missing_files) + "."
        )
    extra_files = sorted(actual_by_file.keys() - expected_by_file.keys())
    if extra_files:
        local_filenames = {f"{app_id}-assets-{a['name']}.gzla": str(a["name"]) for a in local_only_declared}
        for extra in extra_files:
            if extra in local_filenames:
                raise ValidationError(
                    f"Unexpected .gzla file {extra} for asset slot {local_filenames[extra]!r}, "
                    "which has download = false and must not be packaged or uploaded."
                )
        if expected_by_file:
            raise ValidationError(
                "The release artifact contains unexpected or misnamed .gzla file(s): "
                + ", ".join(extra_files)
                + " (expected: "
                + ", ".join(sorted(expected_by_file.keys()))
                + ")."
            )
        raise ValidationError(
            "The release artifact contains unexpected .gzla file(s): "
            + ", ".join(extra_files)
            + " (all declared [[assets]] slots have download = false)."
        )

    checked_by_name: dict[str, CheckedAssetPack] = {}
    for decl in hosted_assets:
        checked = check_asset_pack(actual_by_file[str(decl["file"])], app_id, decl)
        checked_by_name[str(decl["name"])] = checked

    seen_pairs: dict[tuple[str, str], str] = {}
    for gzl in gzl_files:
        manifest, gzl_infos, gzl_size, gzl_unpacked = read_gzl_summary(gzl)
        target, tier = manifest.get("target"), manifest.get("tier")
        if not isinstance(target, str) or not isinstance(tier, str):
            raise ValidationError(f"{gzl.name}: manifest.json has no target and tier.")
        pair = (target, tier)
        if pair in seen_pairs:
            raise ValidationError(f"{seen_pairs[pair]} and {gzl.name} are both {target} {tier} packages.")
        if pair not in pkg_specs:
            raise ValidationError(
                f"{gzl.name} is a {target} {tier} package, which no [[packages]] entry in gizlet.toml describes."
            )
        seen_pairs[pair] = gzl.name

        pkg_decl = pkg_specs[pair]
        wanted_asset_names = pkg_decl.assets
        if wanted_asset_names:
            pkg_decls = [decl_by_name[aname] for aname in wanted_asset_names]
            expected_schema = 5 if any(asset_uses_schema5(d) for d in pkg_decls) else 4
            if manifest.get("id") != app_id:
                raise ValidationError(
                    f"{gzl.name}: manifest.json has id {manifest.get('id')!r}, gizlet.toml says {app_id!r}."
                )
            schema = manifest.get("schema")
            if not is_exact_int(schema) or schema != expected_schema:
                raise ValidationError(
                    f"{gzl.name}: manifest.json has schema {schema!r}, "
                    f"but packages with [[assets]] must use schema {expected_schema}."
                )
            if manifest.get("kind") != kind or manifest.get("kind") not in ("app", "service"):
                raise ValidationError(
                    f"{gzl.name}: manifest.json has kind {manifest.get('kind')!r}, gizlet.toml says {kind!r}."
                )
            got_assets = manifest.get("assets")
            if not isinstance(got_assets, list) or len(got_assets) != len(wanted_asset_names):
                raise ValidationError(
                    f"{gzl.name}: manifest.json assets does not match gizlet.toml ({len(wanted_asset_names)} expected)."
                )
            allowed_keys = MANIFEST_ASSET_KEYS_V5 if expected_schema == 5 else MANIFEST_ASSET_KEYS
            packs: list[CheckedAssetPack] = []
            pkg_local_only: list[dict[str, object]] = []
            for idx, decl in enumerate(pkg_decls):
                aname = str(decl["name"])
                got = got_assets[idx]
                if not isinstance(got, dict):
                    raise ValidationError(f"{gzl.name}: manifest.json assets[{idx}] must be an object.")
                for k in got:
                    if k not in allowed_keys:
                        raise ValidationError(f"{gzl.name}: manifest.json assets[{idx}] has unexpected field {k!r}.")
                got_mount = "" if "mount" not in got else got["mount"]
                if expected_schema == 4:
                    pack = checked_by_name[aname]
                    packs.append(pack)
                    if (
                        got.get("name") != pack.name
                        or got_mount != pack.mount
                        or not is_exact_int(got.get("size"))
                        or got.get("size") != pack.size
                        or got.get("sha256") != pack.sha256
                    ):
                        raise ValidationError(
                            f"{gzl.name}: manifest.json assets[{idx}] does not match {pack.file} "
                            f"(expected name={pack.name!r}, mount={pack.mount!r}, size={pack.size}, sha256={pack.sha256})."
                        )
                else:
                    exp_download = bool(decl["download"])
                    exp_required = bool(decl["required"])
                    exp_kind = str(decl["kind"])
                    exp_mount = str(decl["mount"])
                    exp_title = decl["title"]
                    exp_titles = decl["titles"]
                    exp_detect = decl["detect"]

                    got_kind = "dir" if "kind" not in got else got["kind"]
                    got_download = True if "download" not in got else got["download"]
                    got_required = True if "required" not in got else got["required"]

                    if not exp_download:
                        pkg_local_only.append(decl)
                        if "size" in got or "sha256" in got:
                            raise ValidationError(
                                f"{gzl.name}: manifest.json assets[{idx}] ({aname}) has download = false "
                                "and must not include size or sha256."
                            )
                        hosted_match = True
                    else:
                        pack = checked_by_name[aname]
                        packs.append(pack)
                        hosted_match = (
                            is_exact_int(got.get("size"))
                            and got.get("size") == pack.size
                            and got.get("sha256") == pack.sha256
                        )

                    got_titles = {} if "titles" not in got else got["titles"]
                    titles_match = isinstance(got_titles, dict) and canonical_json(got_titles) == canonical_json(
                        exp_titles
                    )
                    raw_got_detect = [] if "detect" not in got else got["detect"]
                    detect_match = canonical_json(normalize_detect_rules(raw_got_detect)) == canonical_json(
                        normalize_detect_rules(exp_detect)
                    )
                    if (
                        got.get("name") != aname
                        or not isinstance(got_mount, str)
                        or got_mount != exp_mount
                        or got_kind != exp_kind
                        or not isinstance(got_download, bool)
                        or got_download != exp_download
                        or not isinstance(got_required, bool)
                        or got_required != exp_required
                        or got.get("title") != exp_title
                        or not titles_match
                        or not detect_match
                        or not hosted_match
                    ):
                        raise ValidationError(
                            f"{gzl.name}: manifest.json assets[{idx}] ({got.get('name')!r}) "
                            f"does not match gizlet.toml slot {aname!r}."
                        )

            total_entries = len(gzl_infos) + sum(p.entries for p in packs)
            if total_entries > MAX_ENTRIES:
                raise ValidationError(
                    f"{gzl.name}: together with its asset packs has more than {MAX_ENTRIES} files."
                )
            total_unpacked = gzl_unpacked + sum(p.unpacked for p in packs)
            if total_unpacked > MAX_UNPACKED:
                raise ValidationError(f"{gzl.name}: together with its asset packs unpacks to more than 4 GiB.")
            if target == WEB_TARGET:
                total_compressed = gzl_size + sum(p.size for p in packs)
                if total_compressed > MAX_WEB_PACKAGE:
                    raise ValidationError(
                        f"{gzl.name}: together with its asset packs exceeds the 512 MiB web package limit."
                    )
                if total_unpacked > MAX_WEB_PACKAGE:
                    raise ValidationError(
                        f"{gzl.name}: together with its asset packs unpacks to more than 512 MiB, the web package limit."
                    )
            check_disjoint_paths(gzl.name, gzl_infos, packs, pkg_local_only)
            check_package_entry(gzl.name, kind, target, pkg_decl, manifest, gzl_infos, packs, pkg_decls)
        else:
            schema = manifest.get("schema")
            if is_exact_int(schema) and schema in (4, 5):
                raise ValidationError(
                    f"{gzl.name}: manifest.json has schema {schema}, which requires non-empty assets declared in gizlet.toml."
                )
            if manifest.get("assets") not in (None, []):
                raise ValidationError(
                    f"{gzl.name}: manifest.json lists assets, but gizlet.toml declares none for {target} ({tier})."
                )
            check_package_entry(gzl.name, kind, target, pkg_decl, manifest, gzl_infos, [], [])

    missing_pkgs = sorted(pkg_specs.keys() - seen_pairs.keys(), key=str)
    if missing_pkgs:
        raise ValidationError(
            "The release artifact is missing .gzl package(s) for "
            + ", ".join(f"{t} ({tier})" for t, tier in missing_pkgs)
            + "."
        )

    if local_only_declared:
        print(
            f"Validated {len(gzl_files)} .gzl package(s), {len(checked_by_name)} .gzla shared asset pack(s), "
            f"and {len(local_only_declared)} local asset slot(s).",
            flush=True,
        )
    else:
        print(
            f"Validated {len(gzl_files)} .gzl package(s) and {len(checked_by_name)} .gzla shared asset pack(s).",
            flush=True,
        )


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--packages", required=True, help="directory containing the release's .gzl and .gzla files")
    p.add_argument("--toml", required=True, help="path to the repository's gizlet.toml")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        validate_release(Path(args.packages), Path(args.toml))
    except ValidationError as e:
        print(f"::error::{command_escape(str(e))}", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
