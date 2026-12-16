#!/usr/bin/env python3
"""Unit tests for .github/scripts/store-release/validate_assets.py."""

from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest import mock
import zipfile

SCRIPT = Path(__file__).with_name("validate_assets.py")
SPEC = importlib.util.spec_from_file_location("store_release_validate_assets", SCRIPT)
assert SPEC and SPEC.loader
MOD = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MOD
SPEC.loader.exec_module(MOD)


def make_gzla(
    path: Path,
    *,
    app_id: str = "io.gizlet.sky",
    name: str = "common",
    mount: str | None = "assets",
    files: dict[str, bytes] | None = None,
    dirs: list[str] | None = None,
    asset_json: dict | None = None,
    checksums_override: bytes | None = None,
    include_checksums: bool = True,
    file_modes: dict[str, int] | None = None,
    extra_by_name: dict[str, bytes] | None = None,
) -> tuple[Path, int, str]:
    if asset_json is None:
        doc: dict = {"schema": 1, "id": app_id, "name": name}
        if mount is not None:
            doc["mount"] = mount
    else:
        doc = asset_json
    asset_bytes = (json.dumps(doc, indent=2) + "\n").encode("utf-8")
    payload = files if files is not None else {"game.pak": b"game-data-payload"}
    if checksums_override is not None:
        checksums_bytes = checksums_override
    else:
        lines = [f"{hashlib.sha256(asset_bytes).hexdigest()}  asset.json"]
        for rel, data in sorted(payload.items()):
            lines.append(f"{hashlib.sha256(data).hexdigest()}  {rel}")
        checksums_bytes = ("\n".join(lines) + "\n").encode("utf-8")

    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as z:
        for d in dirs or []:
            zi = zipfile.ZipInfo(d if d.endswith("/") else f"{d}/", date_time=(2026, 12, 12, 9, 0, 0))
            zi.create_system = 3
            zi.external_attr = (0o040755 << 16) | 0x10
            z.writestr(zi, b"")
        entries: list[tuple[str, bytes]] = [("asset.json", asset_bytes), *sorted(payload.items())]
        if include_checksums:
            entries.append(("CHECKSUMS", checksums_bytes))
        for ename, data in entries:
            zi = zipfile.ZipInfo(ename, date_time=(2026, 12, 12, 9, 0, 0))
            zi.create_system = 3
            mode = (file_modes or {}).get(ename, 0o100644)
            zi.external_attr = mode << 16
            if extra_by_name and ename in extra_by_name:
                zi.extra = extra_by_name[ename]
            z.writestr(zi, data)
    raw = path.read_bytes()
    return path, len(raw), hashlib.sha256(raw).hexdigest()


def make_gzl(
    path: Path,
    *,
    app_id: str = "io.gizlet.sky",
    version: str = "0.1.0-dev.5",
    target: str = "aarch64-unknown-linux-gnu",
    tier: str = "lite",
    schema: int = 4,
    kind: str = "app",
    entry: str | None = "bin/sky",
    runner: str | None = None,
    payload: str | None = None,
    assets: list[dict] | None = None,
    files: dict[str, bytes] | None = None,
    dirs: list[str] | None = None,
) -> Path:
    manifest: dict = {
        "schema": schema,
        "kind": kind,
        "id": app_id,
        "name": "Sky",
        "version": version,
        "runtime": 1,
        "target": target,
        "tier": tier,
    }
    if entry is not None:
        manifest["entry"] = entry
    if runner is not None:
        manifest["runner"] = runner
    if payload is not None:
        manifest["payload"] = payload
    if assets is not None:
        manifest["assets"] = assets
    manifest_bytes = (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    zip_files = files if files is not None else ({entry: b"\x7fELF" + b"\x00" * 32} if entry else {})
    lines = [f"{hashlib.sha256(manifest_bytes).hexdigest()}  manifest.json"]
    for rel, data in sorted(zip_files.items()):
        lines.append(f"{hashlib.sha256(data).hexdigest()}  {rel}")
    checksums_bytes = ("\n".join(lines) + "\n").encode("utf-8")

    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as z:
        for d in dirs or []:
            zi = zipfile.ZipInfo(d if d.endswith("/") else f"{d}/", date_time=(2026, 12, 12, 9, 0, 0))
            zi.create_system = 3
            zi.external_attr = (0o040755 << 16) | 0x10
            z.writestr(zi, b"")
        for ename, data in [("manifest.json", manifest_bytes), *sorted(zip_files.items()), ("CHECKSUMS", checksums_bytes)]:
            zi = zipfile.ZipInfo(ename, date_time=(2026, 12, 12, 9, 0, 0))
            zi.create_system = 3
            zi.external_attr = (0o100755 if ename == entry else 0o100644) << 16
            z.writestr(zi, data)
    return path


class ValidateAssetsTests(unittest.TestCase):
    def test_single_package_repo_passes_and_rejects_extra_gzla_or_schema4(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            toml = t / "gizlet.toml"
            pkgs = t / "pkgs"
            pkgs.mkdir()
            toml.write_text(
                'id = "io.gizlet.sky"\nname = "Sky"\nversion = "0.1.0"\n\n'
                '[[packages]]\ntarget = "aarch64-unknown-linux-gnu"\ntier = "lite"\nentry = "bin/sky"\n',
                encoding="utf-8",
            )
            make_gzl(pkgs / "io.gizlet.sky-0.1.0-aarch64-unknown-linux-gnu-lite.gzl", schema=2)
            self.assertEqual(MOD.main(["--packages", str(pkgs), "--toml", str(toml)]), 0)

            extra_gzla = pkgs / "io.gizlet.sky-assets-common.gzla"
            make_gzla(extra_gzla)
            with self.assertRaises(MOD.ValidationError):
                MOD.validate_release(pkgs, toml)
            extra_gzla.unlink()

            make_gzl(pkgs / "io.gizlet.sky-0.1.0-aarch64-unknown-linux-gnu-lite.gzl", schema=4, assets=[])
            with self.assertRaises(MOD.ValidationError):
                MOD.validate_release(pkgs, toml)

            make_gzl(pkgs / "io.gizlet.sky-0.1.0-aarch64-unknown-linux-gnu-lite.gzl", schema=5, assets=[])
            with self.assertRaises(MOD.ValidationError):
                MOD.validate_release(pkgs, toml)

    def test_split_assets_multi_pack_nested_mounts_and_mixed_targets_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            toml = t / "gizlet.toml"
            pkgs = t / "pkgs"
            pkgs.mkdir()
            toml.write_text(
                'id = "io.gizlet.sky"\nname = "Sky"\nversion = "0.1.0"\nkind = "app"\n\n'
                '[[assets]]\nname = "root_pack.1-a"\n\n'
                '[[assets]]\nname = "base"\nmount = "assets"\n\n'
                '[[assets]]\nname = "hd"\nmount = "assets/hd"\n\n'
                '[[packages]]\ntarget = "aarch64-unknown-linux-gnu"\ntier = "lite"\nentry = "bin/sky"\n'
                'assets = ["root_pack.1-a", "base"]\n\n'
                '[[packages]]\ntarget = "wasm32-unknown-emscripten"\ntier = "full"\nentry = "index.html"\n'
                'assets = ["root_pack.1-a", "base", "hd"]\n\n'
                '[[packages]]\ntarget = "x86_64-pc-windows-msvc"\ntier = "full"\nentry = "bin/sky.exe"\n',
                encoding="utf-8",
            )
            # Omit mount in asset.json for root_pack.1-a (defaults to "").
            _, r_size, r_sha = make_gzla(
                pkgs / "io.gizlet.sky-assets-root_pack.1-a.gzla",
                name="root_pack.1-a",
                mount=None,
                files={"audio/theme.ogg": b"ogg"},
            )
            _, b_size, b_sha = make_gzla(
                pkgs / "io.gizlet.sky-assets-base.gzla",
                name="base",
                mount="assets",
                dirs=["hd/"],
                files={"base.pak": b"base"},
            )
            _, h_size, h_sha = make_gzla(
                pkgs / "io.gizlet.sky-assets-hd.gzla",
                name="hd",
                mount="assets/hd",
                files={"tex.pak": b"hdtex"},
            )

            # Shared directory `assets/` in .gzl and `hd/` in base.gzla with nested mount `assets/hd`.
            make_gzl(
                pkgs / "io.gizlet.sky-0.1.0-dev.5-aarch64-unknown-linux-gnu-lite.gzl",
                target="aarch64-unknown-linux-gnu",
                tier="lite",
                schema=4,
                dirs=["assets/"],
                assets=[
                    {"name": "root_pack.1-a", "size": r_size, "sha256": r_sha},
                    {"name": "base", "mount": "assets", "size": b_size, "sha256": b_sha},
                ],
            )
            make_gzl(
                pkgs / "io.gizlet.sky-0.1.0-dev.5-wasm32-unknown-emscripten-full.gzl",
                target="wasm32-unknown-emscripten",
                tier="full",
                entry="index.html",
                schema=4,
                files={"index.html": b"<html></html>"},
                assets=[
                    {"name": "root_pack.1-a", "mount": "", "size": r_size, "sha256": r_sha},
                    {"name": "base", "mount": "assets", "size": b_size, "sha256": b_sha},
                    {"name": "hd", "mount": "assets/hd", "size": h_size, "sha256": h_sha},
                ],
            )
            make_gzl(
                pkgs / "io.gizlet.sky-0.1.0-dev.5-x86_64-pc-windows-msvc-full.gzl",
                target="x86_64-pc-windows-msvc",
                tier="full",
                entry="bin/sky.exe",
                schema=2,
            )

            MOD.validate_release(pkgs, toml)

    def test_rejects_misnamed_singular_or_versioned_gzla(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            toml = t / "gizlet.toml"
            pkgs = t / "pkgs"
            pkgs.mkdir()
            toml.write_text(
                'id = "io.gizlet.sky"\nname = "Sky"\nversion = "0.1.0"\n\n'
                '[[assets]]\nname = "common"\nmount = "assets"\n\n'
                '[[packages]]\ntarget = "aarch64-unknown-linux-gnu"\ntier = "lite"\nentry = "bin/sky"\n'
                'assets = ["common"]\n',
                encoding="utf-8",
            )
            _, size, sha = make_gzla(pkgs / "io.gizlet.sky-asset-common.gzla", name="common", mount="assets")
            make_gzl(
                pkgs / "io.gizlet.sky-0.1.0-aarch64-unknown-linux-gnu-lite.gzl",
                assets=[{"name": "common", "mount": "assets", "size": size, "sha256": sha}],
            )
            with self.assertRaises(MOD.ValidationError) as ctx:
                MOD.validate_release(pkgs, toml)
            self.assertIn("io.gizlet.sky-assets-common.gzla", str(ctx.exception))

    def test_rejects_invalid_asset_json_and_bad_checksums(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            decl = {"name": "common", "mount": "assets", "file": "io.gizlet.sky-assets-common.gzla"}

            bad_docs = [
                {"schema": 1, "id": "io.gizlet.sky", "name": "common", "mount": "assets", "version": "0.1.0"},
                {"schema": 1, "id": "io.gizlet.sky", "name": "common", "mount": "assets", "target": "x"},
                {"schema": 1, "id": "io.gizlet.sky", "name": "common", "mount": "assets", "tier": "lite"},
                {"schema": 1, "id": "io.gizlet.sky", "name": "common", "mount": "assets", "extra": 1},
                {"schema": 2, "id": "io.gizlet.sky", "name": "common", "mount": "assets"},
                {"schema": True, "id": "io.gizlet.sky", "name": "common", "mount": "assets"},
                {"schema": 1, "id": "io.gizlet.other", "name": "common", "mount": "assets"},
                {"schema": 1, "id": "io.gizlet.sky", "name": "common", "mount": "wrong"},
            ]
            for i, doc in enumerate(bad_docs):
                p, _, _ = make_gzla(t / f"bad-{i}.gzla", asset_json=doc)
                with self.assertRaises(MOD.ValidationError, msg=f"bad_docs[{i}]"):
                    MOD.check_asset_pack(p, "io.gizlet.sky", decl)

            p_no_cs, _, _ = make_gzla(t / "no-cs.gzla", include_checksums=False)
            with self.assertRaises(MOD.ValidationError):
                MOD.check_asset_pack(p_no_cs, "io.gizlet.sky", decl)

            # Wrong SHA-256 for game.pak in CHECKSUMS.
            asset_bytes = (json.dumps({"schema": 1, "id": "io.gizlet.sky", "name": "common", "mount": "assets"}, indent=2) + "\n").encode()
            tampered_cs = f"{hashlib.sha256(asset_bytes).hexdigest()}  asset.json\n{'0' * 64}  game.pak\n".encode()
            p_bad_sha, _, _ = make_gzla(t / "bad-sha.gzla", checksums_override=tampered_cs)
            with self.assertRaises(MOD.ValidationError) as ctx:
                MOD.check_asset_pack(p_bad_sha, "io.gizlet.sky", decl)
            self.assertIn("CHECKSUMS mismatch", str(ctx.exception))

    def test_rejects_unsafe_gzla_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            decl = {"name": "common", "mount": "assets", "file": "io.gizlet.sky-assets-common.gzla"}

            p_manifest, _, _ = make_gzla(t / "m.gzla", files={"sub/MANIFEST.JSON": b"{}"})
            with self.assertRaises(MOD.ValidationError):
                MOD.check_asset_pack(p_manifest, "io.gizlet.sky", decl)

            p_gizlet, _, _ = make_gzla(t / "g.gzla", files={".gizlet/x": b"1"})
            with self.assertRaises(MOD.ValidationError):
                MOD.check_asset_pack(p_gizlet, "io.gizlet.sky", decl)

            p_symlink, _, _ = make_gzla(t / "sym.gzla", file_modes={"game.pak": 0o120777})
            with self.assertRaises(MOD.ValidationError):
                MOD.check_asset_pack(p_symlink, "io.gizlet.sky", decl)

            p_setuid, _, _ = make_gzla(t / "suid.gzla", file_modes={"game.pak": 0o104755})
            with self.assertRaises(MOD.ValidationError):
                MOD.check_asset_pack(p_setuid, "io.gizlet.sky", decl)

            p_unicode_extra, _, _ = make_gzla(
                t / "upath.gzla",
                extra_by_name={"game.pak": struct.pack("<HH", 0x7075, 4) + b"abcd"},
            )
            with self.assertRaises(MOD.ValidationError):
                MOD.check_asset_pack(p_unicode_extra, "io.gizlet.sky", decl)

            p_case, _, _ = make_gzla(t / "case.gzla", files={"a.pak": b"1", "A.pak": b"2"})
            with self.assertRaises(MOD.ValidationError):
                MOD.check_asset_pack(p_case, "io.gizlet.sky", decl)

    def test_rejects_schema4_manifest_mismatches_and_runtime_assets(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            toml = t / "gizlet.toml"
            pkgs = t / "pkgs"
            pkgs.mkdir()

            # Runtime cannot declare [[assets]].
            toml.write_text(
                'id = "io.gizlet.rt"\nname = "RT"\nversion = "0.1.0"\nkind = "runtime"\n\n'
                '[[assets]]\nname = "common"\n\n'
                '[[packages]]\ntarget = "aarch64-unknown-linux-gnu"\ntier = "lite"\nassets = ["common"]\n',
                encoding="utf-8",
            )
            with self.assertRaises(MOD.ValidationError):
                MOD.parse_toml_assets(toml)

            # Standard split toml.
            toml.write_text(
                'id = "io.gizlet.sky"\nname = "Sky"\nversion = "0.1.0"\n\n'
                '[[assets]]\nname = "common"\nmount = "assets"\n\n'
                '[[packages]]\ntarget = "aarch64-unknown-linux-gnu"\ntier = "lite"\nentry = "bin/sky"\n'
                'assets = ["common"]\n',
                encoding="utf-8",
            )
            _, size, sha = make_gzla(pkgs / "io.gizlet.sky-assets-common.gzla", name="common", mount="assets")
            gzl_path = pkgs / "io.gizlet.sky-0.1.0-aarch64-unknown-linux-gnu-lite.gzl"

            # Wrong sha256.
            make_gzl(gzl_path, assets=[{"name": "common", "mount": "assets", "size": size, "sha256": "0" * 64}])
            with self.assertRaises(MOD.ValidationError):
                MOD.validate_release(pkgs, toml)

            # Extra key `file` in manifest.assets.
            make_gzl(
                gzl_path,
                assets=[{"name": "common", "mount": "assets", "size": size, "sha256": sha, "file": "x.gzla"}],
            )
            with self.assertRaises(MOD.ValidationError):
                MOD.validate_release(pkgs, toml)

            # Schema 3 instead of 4.
            make_gzl(
                gzl_path,
                schema=3,
                assets=[{"name": "common", "mount": "assets", "size": size, "sha256": sha}],
            )
            with self.assertRaises(MOD.ValidationError):
                MOD.validate_release(pkgs, toml)

    def test_rejects_cross_pack_collisions_and_web_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            toml = t / "gizlet.toml"
            pkgs = t / "pkgs"
            pkgs.mkdir()
            toml.write_text(
                'id = "io.gizlet.sky"\nname = "Sky"\nversion = "0.1.0"\n\n'
                '[[assets]]\nname = "base"\nmount = "assets"\n\n'
                '[[assets]]\nname = "hd"\nmount = "assets/hd"\n\n'
                '[[packages]]\ntarget = "wasm32-unknown-emscripten"\ntier = "full"\nentry = "index.html"\n'
                'assets = ["base", "hd"]\n',
                encoding="utf-8",
            )
            # base has assets/hd/tex.pak, hd mounts tex.pak at assets/hd/tex.pak -> collision!
            _, b_size, b_sha = make_gzla(
                pkgs / "io.gizlet.sky-assets-base.gzla",
                name="base",
                mount="assets",
                files={"hd/tex.pak": b"1"},
            )
            _, h_size, h_sha = make_gzla(
                pkgs / "io.gizlet.sky-assets-hd.gzla",
                name="hd",
                mount="assets/hd",
                files={"tex.pak": b"2"},
            )
            gzl_path = pkgs / "io.gizlet.sky-0.1.0-wasm32-unknown-emscripten-full.gzl"
            make_gzl(
                gzl_path,
                target="wasm32-unknown-emscripten",
                tier="full",
                entry="index.html",
                files={"index.html": b"<html></html>"},
                assets=[
                    {"name": "base", "mount": "assets", "size": b_size, "sha256": b_sha},
                    {"name": "hd", "mount": "assets/hd", "size": h_size, "sha256": h_sha},
                ],
            )
            with self.assertRaises(MOD.ValidationError) as ctx:
                MOD.validate_release(pkgs, toml)
            self.assertIn("collides", str(ctx.exception))

            # Fix collision and verify web size limit enforcement.
            _, b_size, b_sha = make_gzla(
                pkgs / "io.gizlet.sky-assets-base.gzla",
                name="base",
                mount="assets",
                files={"base.pak": b"x" * 2048},
            )
            make_gzl(
                gzl_path,
                target="wasm32-unknown-emscripten",
                tier="full",
                entry="index.html",
                files={"index.html": b"<html></html>"},
                assets=[
                    {"name": "base", "mount": "assets", "size": b_size, "sha256": b_sha},
                    {"name": "hd", "mount": "assets/hd", "size": h_size, "sha256": h_sha},
                ],
            )
            MOD.validate_release(pkgs, toml)
            with mock.patch.object(MOD, "MAX_WEB_PACKAGE", 1024):
                with self.assertRaises(MOD.ValidationError) as ctx:
                    MOD.validate_release(pkgs, toml)
                self.assertIn("512 MiB", str(ctx.exception))

    def test_schema5_pm_gta_sa_local_dir_plus_optional_hosted_dlc(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            toml = t / "gizlet.toml"
            pkgs = t / "pkgs"
            pkgs.mkdir()
            toml.write_text(
                'id = "io.gizlet.pm-gta-sa"\nname = "GTA SA"\nversion = "0.1.0"\nkind = "app"\n\n'
                '[[assets]]\nname = "gamedata"\ntitle = "GTA: San Andreas Data"\n'
                'titles = { zh-CN = "圣安地列斯游戏数据" }\nmount = ""\nkind = "dir"\n'
                'download = false\nrequired = true\n\n'
                '[[assets.detect]]\ndirs = ["gtasa", "gtasa_zh", "GTA San Andreas"]\n'
                'files = ["libGTASA.so", "CINFO.BIN", "assets/Fonts/GTALICENSE-REGULAR.TTF"]\n\n'
                '[[assets]]\nname = "zh-patch"\ntitle = "Simplified Chinese UI Pack"\n'
                'titles = { zh-CN = "简体中文界面扩展包" }\nmount = "patches/zh"\n'
                'download = true\nrequired = false\n\n'
                '[[packages]]\ntarget = "aarch64-unknown-linux-gnu"\ntier = "lite"\n'
                'runner = "github.com/gizlet/runtime-pm"\nentry = "port.sh"\n'
                'assets = ["gamedata", "zh-patch"]\n',
                encoding="utf-8",
            )
            _, zh_size, zh_sha = make_gzla(
                pkgs / "io.gizlet.pm-gta-sa-assets-zh-patch.gzla",
                app_id="io.gizlet.pm-gta-sa",
                name="zh-patch",
                mount="patches/zh",
                files={"ui.txt": b"zh"},
            )
            gzl_path = pkgs / "io.gizlet.pm-gta-sa-0.1.0-aarch64-unknown-linux-gnu-lite.gzl"
            detect = [
                {
                    "dirs": ["gtasa", "gtasa_zh", "GTA San Andreas"],
                    "files": ["libGTASA.so", "CINFO.BIN", "assets/Fonts/GTALICENSE-REGULAR.TTF"],
                }
            ]
            make_gzl(
                gzl_path,
                app_id="io.gizlet.pm-gta-sa",
                version="0.1.0",
                schema=5,
                runner="github.com/gizlet/runtime-pm",
                entry="port.sh",
                files={"port.sh": b"#!/bin/sh\necho hi\n", "gtasa": b"loader"},
                assets=[
                    {
                        "name": "gamedata",
                        "title": "GTA: San Andreas Data",
                        "titles": {"zh-CN": "圣安地列斯游戏数据"},
                        "kind": "dir",
                        "mount": "",
                        "download": False,
                        "required": True,
                        "detect": detect,
                    },
                    {
                        "name": "zh-patch",
                        "title": "Simplified Chinese UI Pack",
                        "titles": {"zh-CN": "简体中文界面扩展包"},
                        "kind": "dir",
                        "mount": "patches/zh",
                        "download": True,
                        "required": False,
                        "size": zh_size,
                        "sha256": zh_sha,
                    },
                ],
            )
            MOD.validate_release(pkgs, toml)

            # Stray .gzla for download = false slot must be rejected clearly.
            stray = pkgs / "io.gizlet.pm-gta-sa-assets-gamedata.gzla"
            make_gzla(stray, app_id="io.gizlet.pm-gta-sa", name="gamedata", mount="")
            with self.assertRaises(MOD.ValidationError) as ctx:
                MOD.validate_release(pkgs, toml)
            self.assertIn("download = false", str(ctx.exception))
            stray.unlink()

            # download = false slot must NOT include size or sha256 in manifest.json.
            make_gzl(
                gzl_path,
                app_id="io.gizlet.pm-gta-sa",
                version="0.1.0",
                schema=5,
                runner="github.com/gizlet/runtime-pm",
                entry="port.sh",
                files={"port.sh": b"#!/bin/sh\necho hi\n"},
                assets=[
                    {
                        "name": "gamedata",
                        "title": "GTA: San Andreas Data",
                        "titles": {"zh-CN": "圣安地列斯游戏数据"},
                        "kind": "dir",
                        "mount": "",
                        "download": False,
                        "required": True,
                        "detect": detect,
                        "size": 123,
                    },
                    {
                        "name": "zh-patch",
                        "title": "Simplified Chinese UI Pack",
                        "titles": {"zh-CN": "简体中文界面扩展包"},
                        "kind": "dir",
                        "mount": "patches/zh",
                        "download": True,
                        "required": False,
                        "size": zh_size,
                        "sha256": zh_sha,
                    },
                ],
            )
            with self.assertRaises(MOD.ValidationError) as ctx:
                MOD.validate_release(pkgs, toml)
            self.assertIn("size or sha256", str(ctx.exception))

    def test_schema5_local_file_rom_shell_zero_gzla_and_runner_local_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            toml = t / "gizlet.toml"
            pkgs = t / "pkgs"
            pkgs.mkdir()
            toml.write_text(
                'id = "io.gizlet.s.aos"\nname = "Castlevania AoS"\nversion = "0.1.0"\n\n'
                '[[assets]]\nname = "rom"\ntitle = "GBA ROM"\ntitles = { zh-CN = "GBA 游戏 ROM" }\n'
                'mount = "rom/aos.gba"\nkind = "file"\ndownload = false\nrequired = true\n\n'
                '[[assets.detect]]\nextensions = [".gba"]\nchecks = [\n'
                '  { offset = 160, equals = "CASTLEVANIA2" },\n'
                '  { offset = 172, equals = ["A2CE", "A2CJ", "A2CP"] },\n'
                ']\n\n'
                '[[packages]]\ntarget = "aarch64-unknown-linux-gnu"\ntier = "lite"\n'
                'runner = "github.com/gizlet/runtime-rag"\nentry = "rom/aos.gba"\n'
                'assets = ["rom"]\n',
                encoding="utf-8",
            )
            gzl_path = pkgs / "io.gizlet.s.aos-0.1.0-aarch64-unknown-linux-gnu-lite.gzl"
            detect = [
                {
                    "extensions": [".gba"],
                    "checks": [
                        {"offset": 160, "equals": "CASTLEVANIA2"},
                        {"offset": 172, "equals": ["A2CE", "A2CJ", "A2CP"]},
                    ],
                }
            ]
            # Parent directory `rom/` in .gzl is allowed; `rom/aos.gba` absent from .gzl is allowed via runner!
            make_gzl(
                gzl_path,
                app_id="io.gizlet.s.aos",
                version="0.1.0",
                schema=5,
                runner="github.com/gizlet/runtime-rag",
                entry="rom/aos.gba",
                files={},
                dirs=["rom/"],
                assets=[
                    {
                        "name": "rom",
                        "title": "GBA ROM",
                        "titles": {"zh-CN": "GBA 游戏 ROM"},
                        "kind": "file",
                        "mount": "rom/aos.gba",
                        "download": False,
                        "required": True,
                        "detect": detect,
                    }
                ],
            )
            MOD.validate_release(pkgs, toml)

            # Bundling rom/aos.gba inside .gzl must fail with local slot mount collision.
            make_gzl(
                gzl_path,
                app_id="io.gizlet.s.aos",
                version="0.1.0",
                schema=5,
                runner="github.com/gizlet/runtime-rag",
                entry="rom/aos.gba",
                files={"rom/aos.gba": b"rom-bytes"},
                assets=[
                    {
                        "name": "rom",
                        "title": "GBA ROM",
                        "titles": {"zh-CN": "GBA 游戏 ROM"},
                        "kind": "file",
                        "mount": "rom/aos.gba",
                        "download": False,
                        "required": True,
                        "detect": detect,
                    }
                ],
            )
            with self.assertRaises(MOD.ValidationError) as ctx:
                MOD.validate_release(pkgs, toml)
            self.assertIn("collides", str(ctx.exception))

            # Stray .gzla when all slots are download = false must fail.
            make_gzl(
                gzl_path,
                app_id="io.gizlet.s.aos",
                version="0.1.0",
                schema=5,
                runner="github.com/gizlet/runtime-rag",
                entry="rom/aos.gba",
                files={},
                assets=[
                    {
                        "name": "rom",
                        "title": "GBA ROM",
                        "titles": {"zh-CN": "GBA 游戏 ROM"},
                        "kind": "file",
                        "mount": "rom/aos.gba",
                        "download": False,
                        "required": True,
                        "detect": detect,
                    }
                ],
            )
            stray = pkgs / "io.gizlet.s.aos-assets-rom.gzla"
            make_gzla(stray, app_id="io.gizlet.s.aos", name="rom", mount="rom/aos.gba")
            with self.assertRaises(MOD.ValidationError) as ctx:
                MOD.validate_release(pkgs, toml)
            self.assertIn("download = false", str(ctx.exception))
            stray.unlink()

    def test_schema5_runner_entry_rules_for_local_dir_and_native_rejection(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            toml = t / "gizlet.toml"
            pkgs = t / "pkgs"
            pkgs.mkdir()

            # 1) Runner + download = false kind = "dir" non-empty mount covers entry under mount/.
            toml.write_text(
                'id = "io.gizlet.dir-runner"\nname = "Dir"\nversion = "0.1.0"\n\n'
                '[[assets]]\nname = "gamedata"\nmount = "gamedata"\nkind = "dir"\ndownload = false\n\n'
                '[[packages]]\ntarget = "aarch64-unknown-linux-gnu"\ntier = "lite"\n'
                'runner = "github.com/gizlet/runtime-pm"\nentry = "gamedata/run.sh"\n'
                'assets = ["gamedata"]\n',
                encoding="utf-8",
            )
            gzl_path = pkgs / "io.gizlet.dir-runner-0.1.0-aarch64-unknown-linux-gnu-lite.gzl"
            make_gzl(
                gzl_path,
                app_id="io.gizlet.dir-runner",
                version="0.1.0",
                schema=5,
                runner="github.com/gizlet/runtime-pm",
                entry="gamedata/run.sh",
                files={},
                assets=[{"name": "gamedata", "kind": "dir", "mount": "gamedata", "download": False, "required": True}],
            )
            MOD.validate_release(pkgs, toml)

            # 2) Runner + entry outside mount/ and absent from .gzl must fail.
            toml.write_text(
                'id = "io.gizlet.dir-runner"\nname = "Dir"\nversion = "0.1.0"\n\n'
                '[[assets]]\nname = "gamedata"\nmount = "gamedata"\nkind = "dir"\ndownload = false\n\n'
                '[[packages]]\ntarget = "aarch64-unknown-linux-gnu"\ntier = "lite"\n'
                'runner = "github.com/gizlet/runtime-pm"\nentry = "other/run.sh"\n'
                'assets = ["gamedata"]\n',
                encoding="utf-8",
            )
            make_gzl(
                gzl_path,
                app_id="io.gizlet.dir-runner",
                version="0.1.0",
                schema=5,
                runner="github.com/gizlet/runtime-pm",
                entry="other/run.sh",
                files={},
                assets=[{"name": "gamedata", "kind": "dir", "mount": "gamedata", "download": False, "required": True}],
            )
            with self.assertRaises(MOD.ValidationError) as ctx:
                MOD.validate_release(pkgs, toml)
            self.assertIn("has no entry file", str(ctx.exception))

            # 3) Native app WITHOUT runner must fail if entry is absent from .gzl even with mount="" local slot.
            toml.write_text(
                'id = "io.gizlet.native"\nname = "Native"\nversion = "0.1.0"\n\n'
                '[[assets]]\nname = "gamedata"\nmount = ""\nkind = "dir"\ndownload = false\n\n'
                '[[packages]]\ntarget = "aarch64-unknown-linux-gnu"\ntier = "lite"\n'
                'entry = "bin/game"\nassets = ["gamedata"]\n',
                encoding="utf-8",
            )
            make_gzl(
                gzl_path,
                app_id="io.gizlet.native",
                version="0.1.0",
                schema=5,
                entry="bin/game",
                files={},
                assets=[{"name": "gamedata", "kind": "dir", "mount": "", "download": False, "required": True}],
            )
            with self.assertRaises(MOD.ValidationError) as ctx:
                MOD.validate_release(pkgs, toml)
            self.assertIn("has no entry file", str(ctx.exception))

            # 4) Runner + download = false mount="" covers root entry without bundling it in .gzl.
            toml.write_text(
                'id = "io.gizlet.root-runner"\nname = "Root"\nversion = "0.1.0"\n\n'
                '[[assets]]\nname = "gamedata"\nmount = ""\nkind = "dir"\ndownload = false\n\n'
                '[[packages]]\ntarget = "aarch64-unknown-linux-gnu"\ntier = "lite"\n'
                'runner = "github.com/gizlet/runtime-pm"\nentry = "start.sh"\nassets = ["gamedata"]\n',
                encoding="utf-8",
            )
            make_gzl(
                gzl_path,
                app_id="io.gizlet.root-runner",
                version="0.1.0",
                schema=5,
                runner="github.com/gizlet/runtime-pm",
                entry="start.sh",
                files={},
                assets=[{"name": "gamedata", "kind": "dir", "mount": "", "download": False, "required": True}],
            )
            MOD.validate_release(pkgs, toml)

    def test_schema5_hybrid_hosted_detect_and_minimal_schema_selection(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            toml = t / "gizlet.toml"
            pkgs = t / "pkgs"
            pkgs.mkdir()
            toml.write_text(
                'id = "io.gizlet.hybrid"\nname = "Hybrid"\nversion = "1.0.0"\n\n'
                '[[assets]]\nname = "base"\nmount = "assets/base"\nkind = "dir"\ndownload = true\nrequired = true\n\n'
                '[[assets]]\nname = "hd"\nmount = "assets/hd"\ndownload = true\nrequired = false\n'
                '[[assets.detect]]\nfiles = ["hd.pak"]\n'
                'checks = [{ file = "hd.pak", contains = "HDTX", head_bytes = 4096 }]\n\n'
                '[[packages]]\ntarget = "aarch64-unknown-linux-gnu"\ntier = "lite"\nentry = "bin/game"\n'
                'assets = ["base"]\n\n'
                '[[packages]]\ntarget = "aarch64-unknown-linux-gnu"\ntier = "full"\nentry = "bin/game"\n'
                'assets = ["base", "hd"]\n',
                encoding="utf-8",
            )
            _, b_size, b_sha = make_gzla(
                pkgs / "io.gizlet.hybrid-assets-base.gzla",
                app_id="io.gizlet.hybrid",
                name="base",
                mount="assets/base",
                files={"base.pak": b"base"},
            )
            _, h_size, h_sha = make_gzla(
                pkgs / "io.gizlet.hybrid-assets-hd.gzla",
                app_id="io.gizlet.hybrid",
                name="hd",
                mount="assets/hd",
                files={"hd.pak": b"HDTX1234"},
            )
            lite_gzl = pkgs / "io.gizlet.hybrid-1.0.0-aarch64-unknown-linux-gnu-lite.gzl"
            full_gzl = pkgs / "io.gizlet.hybrid-1.0.0-aarch64-unknown-linux-gnu-full.gzl"

            # Lite references only plain required hosted dir -> must be Schema 4.
            make_gzl(
                lite_gzl,
                app_id="io.gizlet.hybrid",
                version="1.0.0",
                tier="lite",
                schema=4,
                entry="bin/game",
                assets=[{"name": "base", "mount": "assets/base", "size": b_size, "sha256": b_sha}],
            )
            # Full adds optional hybrid hosted+detect slot -> must be Schema 5; default head_bytes=4096 may be omitted!
            make_gzl(
                full_gzl,
                app_id="io.gizlet.hybrid",
                version="1.0.0",
                tier="full",
                schema=5,
                entry="bin/game",
                assets=[
                    {"name": "base", "kind": "dir", "mount": "assets/base", "download": True, "required": True, "size": b_size, "sha256": b_sha},
                    {
                        "name": "hd",
                        "kind": "dir",
                        "mount": "assets/hd",
                        "download": True,
                        "required": False,
                        "detect": [{"files": ["hd.pak"], "checks": [{"file": "hd.pak", "contains": "HDTX"}]}],
                        "size": h_size,
                        "sha256": h_sha,
                    },
                ],
            )
            MOD.validate_release(pkgs, toml)

            # Using schema 5 on the plain lite package must be rejected (minimal schema is 4).
            make_gzl(
                lite_gzl,
                app_id="io.gizlet.hybrid",
                version="1.0.0",
                tier="lite",
                schema=5,
                entry="bin/game",
                assets=[
                    {"name": "base", "kind": "dir", "mount": "assets/base", "download": True, "required": True, "size": b_size, "sha256": b_sha}
                ],
            )
            with self.assertRaises(MOD.ValidationError) as ctx:
                MOD.validate_release(pkgs, toml)
            self.assertIn("must use schema 4", str(ctx.exception))

            # Restore lite, break full by claiming schema 4 -> must be rejected (needs schema 5).
            make_gzl(
                lite_gzl,
                app_id="io.gizlet.hybrid",
                version="1.0.0",
                tier="lite",
                schema=4,
                entry="bin/game",
                assets=[{"name": "base", "mount": "assets/base", "size": b_size, "sha256": b_sha}],
            )
            make_gzl(
                full_gzl,
                app_id="io.gizlet.hybrid",
                version="1.0.0",
                tier="full",
                schema=4,
                entry="bin/game",
                assets=[
                    {"name": "base", "mount": "assets/base", "size": b_size, "sha256": b_sha},
                    {"name": "hd", "mount": "assets/hd", "size": h_size, "sha256": h_sha},
                ],
            )
            with self.assertRaises(MOD.ValidationError) as ctx:
                MOD.validate_release(pkgs, toml)
            self.assertIn("must use schema 5", str(ctx.exception))

    def test_schema5_local_mount_collision_with_hosted_gzla(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            toml = t / "gizlet.toml"
            pkgs = t / "pkgs"
            pkgs.mkdir()
            toml.write_text(
                'id = "io.gizlet.col"\nname = "Col"\nversion = "1.0.0"\n\n'
                '[[assets]]\nname = "hosted"\nmount = "assets"\ndownload = true\n\n'
                '[[assets]]\nname = "local"\nmount = "assets/sub"\ndownload = false\n\n'
                '[[packages]]\ntarget = "aarch64-unknown-linux-gnu"\ntier = "lite"\nentry = "bin/game"\n'
                'assets = ["hosted", "local"]\n',
                encoding="utf-8",
            )
            _, h_size, h_sha = make_gzla(
                pkgs / "io.gizlet.col-assets-hosted.gzla",
                app_id="io.gizlet.col",
                name="hosted",
                mount="assets",
                files={"sub/conflict.bin": b"x"},
            )
            make_gzl(
                pkgs / "io.gizlet.col-1.0.0-aarch64-unknown-linux-gnu-lite.gzl",
                app_id="io.gizlet.col",
                version="1.0.0",
                schema=5,
                entry="bin/game",
                assets=[
                    {"name": "hosted", "kind": "dir", "mount": "assets", "download": True, "required": True, "size": h_size, "sha256": h_sha},
                    {"name": "local", "kind": "dir", "mount": "assets/sub", "download": False, "required": True},
                ],
            )
            with self.assertRaises(MOD.ValidationError) as ctx:
                MOD.validate_release(pkgs, toml)
            self.assertIn("collides", str(ctx.exception))

    def test_schema5_toml_validation_overlaps_and_detect_primitives(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            toml = t / "gizlet.toml"

            def wrap(assets_toml: str, pkg_assets: str = '["a"]') -> str:
                return (
                    'id = "io.gizlet.val"\nname = "Val"\nversion = "1.0.0"\n\n'
                    f"{assets_toml}\n\n"
                    '[[packages]]\ntarget = "aarch64-unknown-linux-gnu"\ntier = "lite"\n'
                    f'entry = "bin/game"\nassets = {pkg_assets}\n'
                )

            bad_cases = [
                # kind="file" requires non-empty mount and download = false
                ('[[assets]]\nname = "a"\nkind = "file"\ndownload = false\nmount = ""', '["a"]', "non-empty"),
                ('[[assets]]\nname = "a"\nkind = "file"\nmount = "rom/a.gba"', '["a"]', "requires download = false"),
                ('[[assets]]\nname = "a"\nkind = "file"\nmount = "rom/a.gba"\ndownload = true', '["a"]', "requires download = false"),
                # overlapping local mounts: root + sub
                (
                    '[[assets]]\nname = "a"\nmount = ""\ndownload = false\n'
                    '[[assets]]\nname = "b"\nmount = "sub"\ndownload = false',
                    '["a", "b"]',
                    "overlapping mount",
                ),
                # overlapping local-mountable hybrid (download=true + detect) case-insensitive
                (
                    '[[assets]]\nname = "a"\nmount = "Assets"\ndownload = true\n[[assets.detect]]\nfiles = ["x.bin"]\n'
                    '[[assets]]\nname = "b"\nmount = "assets/hd"\ndownload = true\n[[assets.detect]]\nfiles = ["y.bin"]',
                    '["a", "b"]',
                    "overlapping mount",
                ),
                # title > 80 chars & bad locale
                (f'[[assets]]\nname = "a"\ntitle = "{"x" * 81}"', '["a"]', "80"),
                ('[[assets]]\nname = "a"\ntitles = { "bad_locale!" = "X" }', '["a"]', "language tag"),
                # > 4 detect rules
                (
                    '[[assets]]\nname = "a"\n' + "\n".join(f'[[assets.detect]]\nfiles = ["f{i}.bin"]' for i in range(5)),
                    '["a"]',
                    "at most 4",
                ),
                # dir mode errors
                ('[[assets]]\nname = "a"\n[[assets.detect]]\ndirs = ["foo"]', '["a"]', "files"),
                ('[[assets]]\nname = "a"\n[[assets.detect]]\nfiles = ["a.bin"]\nextensions = [".bin"]', '["a"]', 'kind = "file"'),
                (f'[[assets]]\nname = "a"\n[[assets.detect]]\nfiles = ["a.bin"]\nsha256 = ["{"a" * 64}"]', '["a"]', 'kind = "file"'),
                ('[[assets]]\nname = "a"\n[[assets.detect]]\nfiles = ["a.bin"]\ndirs = ["a/b"]', '["a"]', "single-segment"),
                ('[[assets]]\nname = "a"\n[[assets.detect]]\nfiles = ["a.bin"]\nroot = "../escape"', '["a"]', "canonical relative"),
                ('[[assets]]\nname = "a"\n[[assets.detect]]\nfiles = ["a.bin"]\nsteam_app_id = 0', '["a"]', "positive integer"),
                ('[[assets]]\nname = "a"\n[[assets.detect]]\nfiles = ["a.bin"]\nregex = ".*"', '["a"]', "not a gizlet.toml field"),
                # file mode errors
                (f'[[assets]]\nname = "a"\nkind = "file"\ndownload = false\nmount = "rom/a.gba"\n[[assets.detect]]\nsha256 = ["{"a" * 64}"]', '["a"]', "extensions"),
                ('[[assets]]\nname = "a"\nkind = "file"\ndownload = false\nmount = "rom/a.gba"\n[[assets.detect]]\nextensions = [".GBA"]', '["a"]', "lowercase dot-prefixed"),
                ('[[assets]]\nname = "a"\nkind = "file"\ndownload = false\nmount = "rom/a.gba"\n[[assets.detect]]\nextensions = ["gba"]', '["a"]', "lowercase dot-prefixed"),
                ('[[assets]]\nname = "a"\nkind = "file"\ndownload = false\nmount = "rom/a.gba"\n[[assets.detect]]\nextensions = [".gba"]\nfiles = ["a.gba"]', '["a"]', 'kind = "dir"'),
                (f'[[assets]]\nname = "a"\nkind = "file"\ndownload = false\nmount = "rom/a.gba"\n[[assets.detect]]\nextensions = [".gba"]\nsha256 = ["{"A" * 64}"]', '["a"]', "64 lowercase hex"),
                # check primitive errors
                ('[[assets]]\nname = "a"\n[[assets.detect]]\nfiles = ["a.bin"]\nchecks = [{ file = "other.bin", min_bytes = 1 }]', '["a"]', "files list"),
                ('[[assets]]\nname = "a"\nkind = "file"\ndownload = false\nmount = "rom/a.gba"\n[[assets.detect]]\nextensions = [".gba"]\nchecks = [{ file = "a.gba", min_bytes = 1 }]', '["a"]', 'kind = "dir"'),
                ('[[assets]]\nname = "a"\nkind = "file"\ndownload = false\nmount = "rom/a.gba"\n[[assets.detect]]\nextensions = [".gba"]\nchecks = [{ min_bytes = 200, max_bytes = 100 }]', '["a"]', "must not exceed"),
                ('[[assets]]\nname = "a"\nkind = "file"\ndownload = false\nmount = "rom/a.gba"\n[[assets.detect]]\nextensions = [".gba"]\nchecks = [{ offset = 1048577, equals = "AB" }]', '["a"]', "1048576"),
                ('[[assets]]\nname = "a"\nkind = "file"\ndownload = false\nmount = "rom/a.gba"\n[[assets.detect]]\nextensions = [".gba"]\nchecks = [{ offset = 0 }]', '["a"]', "together"),
                (f'[[assets]]\nname = "a"\nkind = "file"\ndownload = false\nmount = "rom/a.gba"\n[[assets.detect]]\nextensions = [".gba"]\nchecks = [{{ offset = 0, equals = "{"a" * 65}" }}]', '["a"]', "64 UTF-8 bytes"),
                ('[[assets]]\nname = "a"\nkind = "file"\ndownload = false\nmount = "rom/a.gba"\n[[assets.detect]]\nextensions = [".gba"]\nchecks = [{ head_bytes = 4096 }]', '["a"]', "requires contains"),
                ('[[assets]]\nname = "a"\nkind = "file"\ndownload = false\nmount = "rom/a.gba"\n[[assets.detect]]\nextensions = [".gba"]\nchecks = [{ contains = "ID", head_bytes = 65537 }]', '["a"]', "65536"),
                ('[[assets]]\nname = "a"\nkind = "file"\ndownload = false\nmount = "rom/a.gba"\n[[assets.detect]]\nextensions = [".gba"]\nchecks = [{}]', '["a"]', "at least one condition"),
                ('[[assets]]\nname = "a"\nkind = "file"\ndownload = false\nmount = "rom/a.gba"\n[[assets.detect]]\nextensions = [".gba"]\nchecks = [{ min_bytes = 1, unknown = true }]', '["a"]', "not a gizlet.toml field"),
            ]
            for idx, (assets_toml, pkg_assets, needle) in enumerate(bad_cases):
                toml.write_text(wrap(assets_toml, pkg_assets), encoding="utf-8")
                with self.assertRaises(MOD.ValidationError, msg=f"bad_cases[{idx}]") as ctx:
                    MOD.parse_toml_assets(toml)
                self.assertIn(needle, str(ctx.exception), f"bad_cases[{idx}]")

            # Valid disjoint local mounts + all 5 check primitives with trailing spaces preserved!
            toml.write_text(
                wrap(
                    '[[assets]]\nname = "a"\nmount = "data"\ndownload = false\n'
                    '[[assets.detect]]\nsteam_app_id = 12345\ndirs = ["My Game"]\n'
                    'files = ["Balatro.exe"]\nexclude = ["demo.flag"]\nroot = "Content"\n'
                    f'checks = [{{ file = "Balatro.exe", min_bytes = 100, max_bytes = 99999999, offset = 0, equals = "MZ  ", contains = "LOVE ", head_bytes = 8192, zip_entries = ["main.lua"], head_sha256 = ["{"0" * 64}"] }}]\n'
                    '[[assets]]\nname = "b"\nmount = "rom/b.gba"\nkind = "file"\ndownload = false\n'
                    f'[[assets.detect]]\nextensions = [".gba"]\nsha256 = ["{"f" * 64}"]',
                    '["a", "b"]',
                ),
                encoding="utf-8",
            )
            _, _, decls, _ = MOD.parse_toml_assets(toml)
            chk = decls[0]["detect"][0]["checks"][0]
            self.assertEqual(chk["equals"], "MZ  ")
            self.assertEqual(chk["contains"], "LOVE ")
            self.assertEqual(chk["zip_entries"], ["main.lua"])
            self.assertEqual(chk["head_sha256"], ["0" * 64])


if __name__ == "__main__":
    unittest.main()
