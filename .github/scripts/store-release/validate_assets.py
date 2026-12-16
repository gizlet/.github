#!/usr/bin/env python3
"""Validate `.gzl` packages and `.gzla` shared asset packs before publishing a GitHub Release.

Checks `gizlet.toml` `[[assets]]` / `[[packages]].assets`, `.gzla` container safety,
`asset.json` (Schema 1), `CHECKSUMS` integrity, `.gzl` Schema 4 `manifest.assets`
consistency, cross-pack path disjointness, and combined size/entry limits.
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
S_IFLNK = 0o120000
SPECIAL_MODES = {
    0o020000: "a character device",
    0o060000: "a block device",
    0o010000: "a FIFO",
    0o140000: "a socket",
}

ASSET_PACK_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,31}$")
CHECKSUM_LINE = re.compile(r"^([0-9a-f]{64})  (.+?)\r?$")
DRIVE_PREFIX = re.compile(r"^[A-Za-z]:")
ASSET_JSON_ALLOWED = frozenset({"schema", "id", "name", "mount"})
ASSET_JSON_FORBIDDEN = ("version", "target", "tier")
MANIFEST_ASSET_KEYS = frozenset({"name", "mount", "size", "sha256"})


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


def parse_toml_assets(toml_path: Path) -> tuple[str, str, list[dict[str, str]], dict[tuple[str, str], list[str]]]:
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

    declared_assets: list[dict[str, str]] = []
    declared_names: set[str] = set()
    if "assets" in doc:
        if kind == "runtime":
            raise ValidationError("gizlet.toml: a runtime cannot declare [[assets]].")
        raw_assets = doc["assets"]
        if not isinstance(raw_assets, list) or len(raw_assets) > MAX_ASSETS:
            raise ValidationError(f"gizlet.toml: [[assets]] must list at most {MAX_ASSETS} asset packs.")
        for i, item in enumerate(raw_assets):
            if not isinstance(item, dict):
                raise ValidationError(f"gizlet.toml: assets[{i}] must be a table.")
            for key in item:
                if key not in ("name", "mount"):
                    raise ValidationError(f"gizlet.toml: assets[{i}].{key} is not a valid [[assets]] field.")
            name = item.get("name")
            if not isinstance(name, str) or not ASSET_PACK_NAME.fullmatch(name):
                raise ValidationError(
                    f"gizlet.toml: assets[{i}].name {name!r} must match ^[a-z0-9][a-z0-9._-]{{0,31}}$."
                )
            if name in declared_names:
                raise ValidationError(f"gizlet.toml: assets[{i}].name {name!r} is listed twice.")
            declared_names.add(name)
            mount = item.get("mount", "")
            if not isinstance(mount, str) or not is_asset_mount(mount):
                raise ValidationError(
                    f"gizlet.toml: assets[{i}].mount {mount!r} must be empty or a canonical relative POSIX path outside .gizlet/."
                )
            declared_assets.append({"name": name, "mount": mount, "file": f"{app_id}-assets-{name}.gzla"})

    raw_packages = doc.get("packages")
    if not isinstance(raw_packages, list) or not raw_packages:
        raise ValidationError("gizlet.toml must list at least one [[packages]] entry.")
    pkg_specs: dict[tuple[str, str], list[str]] = {}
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
        refs: list[str] = []
        if "assets" in pkg:
            if kind == "runtime":
                raise ValidationError(f"gizlet.toml: packages[{i}].assets is not allowed for runtimes.")
            raw_refs = pkg["assets"]
            if not isinstance(raw_refs, list) or len(raw_refs) > MAX_ASSETS:
                raise ValidationError(f"gizlet.toml: packages[{i}].assets must list at most {MAX_ASSETS} names.")
            seen_refs: set[str] = set()
            for j, ref in enumerate(raw_refs):
                if not isinstance(ref, str) or ref not in declared_names:
                    raise ValidationError(
                        f"gizlet.toml: packages[{i}].assets[{j}] {ref!r} is not declared in [[assets]]."
                    )
                if ref in seen_refs:
                    raise ValidationError(f"gizlet.toml: packages[{i}].assets lists {ref!r} twice.")
                seen_refs.add(ref)
                referenced_assets.add(ref)
                refs.append(ref)
        pkg_specs[pair] = refs

    unreferenced = [a["name"] for a in declared_assets if a["name"] not in referenced_assets]
    if unreferenced:
        raise ValidationError(
            f"gizlet.toml: [[assets]] {', '.join(unreferenced)} not referenced by any [[packages]] entry."
        )
    return app_id, kind, declared_assets, pkg_specs


def check_asset_pack(path: Path, app_id: str, decl: dict[str, str]) -> CheckedAssetPack:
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
    except ValidationError:
        raise
    except (zipfile.BadZipFile, zlib.error, KeyError, NotImplementedError, OSError, ValueError) as e:
        raise ValidationError(f"{path.name}: invalid ZIP archive ({e}).") from None

    return CheckedAssetPack(
        file=path.name,
        name=decl["name"],
        mount=decl["mount"],
        size=size,
        sha256=digest,
        entries=len(infos),
        unpacked=unpacked,
        mounted=mounted,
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
    gzl_name: str, gzl_infos: list[zipfile.ZipInfo], packs: list[CheckedAssetPack]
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
            if is_exact_int(manifest.get("schema")) and manifest.get("schema") == 4:
                raise ValidationError(
                    f"{gzl.name}: manifest.json has schema 4, which requires non-empty [[assets]] in gizlet.toml."
                )
            if manifest.get("assets") not in (None, []):
                raise ValidationError(
                    f"{gzl.name}: manifest.json lists assets, but gizlet.toml declares no [[assets]]."
                )
        return

    expected_by_file = {a["file"]: a for a in declared_assets}
    actual_by_file = {p.name: p for p in gzla_files}
    missing_files = sorted(expected_by_file.keys() - actual_by_file.keys())
    if missing_files:
        raise ValidationError(
            "The release artifact is missing expected .gzla shared asset pack(s): " + ", ".join(missing_files) + "."
        )
    extra_files = sorted(actual_by_file.keys() - expected_by_file.keys())
    if extra_files:
        raise ValidationError(
            "The release artifact contains unexpected or misnamed .gzla file(s): "
            + ", ".join(extra_files)
            + " (expected: "
            + ", ".join(sorted(expected_by_file.keys()))
            + ")."
        )

    checked_by_name: dict[str, CheckedAssetPack] = {}
    for decl in declared_assets:
        checked = check_asset_pack(actual_by_file[decl["file"]], app_id, decl)
        checked_by_name[decl["name"]] = checked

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

        wanted_asset_names = pkg_specs[pair]
        if wanted_asset_names:
            if manifest.get("id") != app_id:
                raise ValidationError(
                    f"{gzl.name}: manifest.json has id {manifest.get('id')!r}, gizlet.toml says {app_id!r}."
                )
            if not is_exact_int(manifest.get("schema")) or manifest.get("schema") != 4:
                raise ValidationError(
                    f"{gzl.name}: manifest.json has schema {manifest.get('schema')!r}, but packages with [[assets]] must use schema 4."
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
            packs: list[CheckedAssetPack] = []
            for idx, aname in enumerate(wanted_asset_names):
                pack = checked_by_name[aname]
                packs.append(pack)
                got = got_assets[idx]
                if not isinstance(got, dict):
                    raise ValidationError(f"{gzl.name}: manifest.json assets[{idx}] must be an object.")
                for k in got:
                    if k not in MANIFEST_ASSET_KEYS:
                        raise ValidationError(f"{gzl.name}: manifest.json assets[{idx}] has unexpected field {k!r}.")
                got_mount = "" if "mount" not in got else got["mount"]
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
            check_disjoint_paths(gzl.name, gzl_infos, packs)
        else:
            if is_exact_int(manifest.get("schema")) and manifest.get("schema") == 4:
                raise ValidationError(
                    f"{gzl.name}: manifest.json has schema 4, which requires non-empty assets declared in gizlet.toml."
                )
            if manifest.get("assets") not in (None, []):
                raise ValidationError(
                    f"{gzl.name}: manifest.json lists assets, but gizlet.toml declares none for {target} ({tier})."
                )

    missing_pkgs = sorted(pkg_specs.keys() - seen_pairs.keys(), key=str)
    if missing_pkgs:
        raise ValidationError(
            "The release artifact is missing .gzl package(s) for "
            + ", ".join(f"{t} ({tier})" for t, tier in missing_pkgs)
            + "."
        )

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
