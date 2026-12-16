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
    entry: str = "bin/sky",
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
        "entry": entry,
    }
    if assets is not None:
        manifest["assets"] = assets
    manifest_bytes = (json.dumps(manifest, indent=2) + "\n").encode("utf-8")
    payload = files if files is not None else {entry: b"\x7fELF" + b"\x00" * 32}
    lines = [f"{hashlib.sha256(manifest_bytes).hexdigest()}  manifest.json"]
    for rel, data in sorted(payload.items()):
        lines.append(f"{hashlib.sha256(data).hexdigest()}  {rel}")
    checksums_bytes = ("\n".join(lines) + "\n").encode("utf-8")

    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as z:
        for d in dirs or []:
            zi = zipfile.ZipInfo(d if d.endswith("/") else f"{d}/", date_time=(2026, 12, 12, 9, 0, 0))
            zi.create_system = 3
            zi.external_attr = (0o040755 << 16) | 0x10
            z.writestr(zi, b"")
        for ename, data in [("manifest.json", manifest_bytes), *sorted(payload.items()), ("CHECKSUMS", checksums_bytes)]:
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


if __name__ == "__main__":
    unittest.main()
