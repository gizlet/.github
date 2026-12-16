#!/usr/bin/env python3
"""Unit tests for .github/scripts/hosted-build/upload.py."""

from __future__ import annotations

import hashlib
import http.server
import importlib.util
import io
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import threading
import unittest
import zipfile
import zlib

SCRIPT = Path(__file__).with_name("upload.py")
SPEC = importlib.util.spec_from_file_location("hosted_build_upload", SCRIPT)
assert SPEC and SPEC.loader
MOD = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MOD
SPEC.loader.exec_module(MOD)


def make_gzl(
    path: Path,
    *,
    version: str = "0.2.4",
    target: str = "aarch64-unknown-linux-gnu",
    tier: str = "lite",
    schema: int = 2,
    kind: str | None = "app",
    assets: list[dict] | None = None,
    extra_files: int = 0,
    with_data_descriptor: bool = False,
) -> Path:
    manifest: dict = {
        "schema": schema,
        "id": "io.gizlet.hosted-ci-demo",
        "name": "Hosted CI 测试",
        "version": version,
        "runtime": 1,
        "target": target,
        "tier": tier,
        "entry": "bin/game",
    }
    if kind is not None:
        manifest["kind"] = kind
    if assets is not None:
        manifest["assets"] = assets
    manifest_bytes = (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    bin_bytes = b"\x7fELF" + b"\x00" * 60 + b"binary-bytes" * 32
    entries: list[tuple[str, bytes, int]] = [("bin/game", bin_bytes, 0o100755 << 16)]
    for i in range(extra_files):
        entries.append((f"data/item-{i:04d}.bin", f"item-{i}".encode("utf-8"), 0o100644 << 16))
    checksum_lines = [f"{hashlib.sha256(manifest_bytes).hexdigest()}  manifest.json"]
    for name, data, _ in entries:
        checksum_lines.append(f"{hashlib.sha256(data).hexdigest()}  {name}")
    checksums_bytes = ("\n".join(checksum_lines) + "\n").encode("utf-8")

    if with_data_descriptor:
        buf = bytearray()
        cds = []

        def add_raw(name: str, data: bytes, external: int, use_dd: bool):
            name_b = name.encode("utf-8")
            crc = zlib.crc32(data) & 0xFFFFFFFF
            comp = zlib.compressobj(6, zlib.DEFLATED, -zlib.MAX_WBITS)
            payload = comp.compress(data) + comp.flush()
            flags = 0x0008 if use_dd else 0
            off = len(buf)
            buf.extend(
                struct.pack(
                    "<IHHHHHIIIHH",
                    0x04034B50,
                    20,
                    flags,
                    8,
                    0x1234,
                    0x5678,
                    0 if use_dd else crc,
                    0 if use_dd else len(payload),
                    0 if use_dd else len(data),
                    len(name_b),
                    0,
                )
            )
            buf.extend(name_b)
            buf.extend(payload)
            if use_dd:
                buf.extend(struct.pack("<IIII", 0x08074B50, crc, len(payload), len(data)))
            cds.append(
                struct.pack(
                    "<IHHHHHHIIIHHHHHII",
                    0x02014B50,
                    (3 << 8) | 20,
                    20,
                    flags,
                    8,
                    0x1234,
                    0x5678,
                    crc,
                    len(payload),
                    len(data),
                    len(name_b),
                    0,
                    0,
                    0,
                    0,
                    external,
                    off,
                )
                + name_b
            )

        add_raw("bin/game", bin_bytes, 0o100755 << 16, True)
        add_raw("manifest.json", manifest_bytes, 0o100644 << 16, False)
        add_raw("CHECKSUMS", checksums_bytes, 0o100644 << 16, False)
        cd_off = len(buf)
        cd_bytes = b"".join(cds)
        buf.extend(cd_bytes)
        buf.extend(struct.pack("<IHHHHIIH", 0x06054B50, 0, 0, len(cds), len(cds), len(cd_bytes), cd_off, 0))
        path.write_bytes(bytes(buf))
        return path

    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as z:
        for name, data, ext in [("manifest.json", manifest_bytes, 0o100644 << 16), *entries, ("CHECKSUMS", checksums_bytes, 0o100644 << 16)]:
            zi = zipfile.ZipInfo(name, date_time=(2026, 12, 12, 9, 0, 0))
            zi.external_attr = ext
            zi.create_system = 3
            z.writestr(zi, data)
    return path


def make_gzla(
    path: Path,
    *,
    app_id: str = "io.gizlet.hosted-ci-demo",
    name: str = "common",
    mount: str | None = "assets",
    files: dict[str, bytes] | None = None,
    asset_json: dict | None = None,
    include_checksums: bool = True,
) -> Path:
    if asset_json is None:
        doc: dict = {"schema": 1, "id": app_id, "name": name}
        if mount is not None:
            doc["mount"] = mount
    else:
        doc = asset_json
    asset_bytes = (json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    payload = files if files is not None else {"pak/game.pak": b"asset-payload-" * 80}
    checksum_lines = [f"{hashlib.sha256(asset_bytes).hexdigest()}  asset.json"]
    for rel, data in sorted(payload.items()):
        checksum_lines.append(f"{hashlib.sha256(data).hexdigest()}  {rel}")
    checksums_bytes = ("\n".join(checksum_lines) + "\n").encode("utf-8")

    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as z:
        entries: list[tuple[str, bytes]] = [("asset.json", asset_bytes), *sorted(payload.items())]
        if include_checksums:
            entries.append(("CHECKSUMS", checksums_bytes))
        for entry_name, data in entries:
            zi = zipfile.ZipInfo(entry_name, date_time=(2026, 12, 12, 9, 0, 0))
            zi.external_attr = 0o100644 << 16
            zi.create_system = 3
            z.writestr(zi, data)
    return path


class PatchedZipTests(unittest.TestCase):
    def test_patches_version_and_preserves_mode_and_data_descriptors(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = make_gzl(Path(tmp) / "pkg.gzl", version="0.2.4", with_data_descriptor=True)
            patched = MOD.PatchedZip.open(p, "0.2.4-dev.12")
            self.assertTrue(patched.patched)
            raw = b"".join(patched.read_range(i, min(199, patched.size - i)) for i in range(0, patched.size, 199))
            self.assertEqual(hashlib.sha256(raw).hexdigest(), patched.sha256)
            with zipfile.ZipFile(io.BytesIO(raw)) as z:
                self.assertIsNone(z.testzip())
                self.assertEqual(json.loads(z.read("manifest.json"))["version"], "0.2.4-dev.12")
                self.assertEqual(z.getinfo("bin/game").external_attr >> 16, 0o100755)
                expected = hashlib.sha256(z.read("manifest.json")).hexdigest()
                self.assertIn(f"{expected}  manifest.json", z.read("CHECKSUMS").decode("utf-8"))

    def test_2000_files_coalesced_and_noop_fast_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = make_gzl(Path(tmp) / "big.gzl", version="1.0.0", extra_files=2000)
            same = MOD.PatchedZip.open(p, "1.0.0")
            self.assertFalse(same.patched)
            self.assertEqual(same.read_range(0, same.size), p.read_bytes())

            patched = MOD.PatchedZip.open(p, "1.0.0-dev.42")
            self.assertTrue(patched.patched)
            self.assertLessEqual(len(patched._segments), 4)
            assembled = patched.read_range(0, patched.size)
            self.assertEqual(hashlib.sha256(assembled).hexdigest(), patched.sha256)
            with zipfile.ZipFile(io.BytesIO(assembled)) as z:
                self.assertIsNone(z.testzip())
                self.assertEqual(len(z.infolist()), 2003)
                self.assertEqual(json.loads(z.read("manifest.json"))["version"], "1.0.0-dev.42")

    def test_patches_schema4_assets_and_version_in_one_zero_copy_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = make_gzl(Path(tmp) / "pkg.gzl", version="0.2.4", schema=2, with_data_descriptor=True)
            want_assets = [{"name": "common", "mount": "assets", "size": 4096, "sha256": "a" * 64}]
            patched = MOD.PatchedZip.open(p, "0.2.4-dev.12", expected_assets=want_assets, expected_kind="app")
            self.assertTrue(patched.patched)
            self.assertTrue(patched.assets_patched)
            raw = patched.read_range(0, patched.size)
            self.assertEqual(hashlib.sha256(raw).hexdigest(), patched.sha256)
            with zipfile.ZipFile(io.BytesIO(raw)) as z:
                self.assertIsNone(z.testzip())
                m = json.loads(z.read("manifest.json"))
                self.assertEqual(m["schema"], 4)
                self.assertEqual(m["kind"], "app")
                self.assertEqual(m["version"], "0.2.4-dev.12")
                self.assertEqual(m["assets"], want_assets)
                self.assertEqual(z.getinfo("bin/game").external_attr >> 16, 0o100755)
                expected = hashlib.sha256(z.read("manifest.json")).hexdigest()
                self.assertIn(f"{expected}  manifest.json", z.read("CHECKSUMS").decode("utf-8"))

    def test_schema4_noop_and_asset_only_repatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            sha_a = "a" * 64
            sha_b = "b" * 64
            # Omitted mount in manifest matches empty mount "".
            p = make_gzl(
                Path(tmp) / "s4.gzl",
                version="0.2.4-dev.9",
                schema=4,
                kind="app",
                assets=[{"name": "common", "size": 100, "sha256": sha_a}],
            )
            same = MOD.PatchedZip.open(
                p,
                "0.2.4-dev.9",
                expected_assets=[{"name": "common", "mount": "", "size": 100, "sha256": sha_a}],
                expected_kind="app",
            )
            self.assertFalse(same.patched)
            self.assertFalse(same.assets_patched)
            self.assertEqual(same.read_range(0, same.size), p.read_bytes())

            updated = MOD.PatchedZip.open(
                p,
                "0.2.4-dev.9",
                expected_assets=[{"name": "common", "mount": "", "size": 200, "sha256": sha_b}],
                expected_kind="app",
            )
            self.assertTrue(updated.patched)
            self.assertTrue(updated.assets_patched)
            with zipfile.ZipFile(io.BytesIO(updated.read_range(0, updated.size))) as z:
                m = json.loads(z.read("manifest.json"))
                self.assertEqual(m["assets"], [{"name": "common", "mount": "", "size": 200, "sha256": sha_b}])

    def test_schema4_adds_kind_for_schema1_and_rejects_runtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            p1 = make_gzl(Path(tmp) / "s1.gzl", version="0.1.0", schema=1, kind=None)
            want = [{"name": "common", "mount": "assets", "size": 50, "sha256": "c" * 64}]
            patched = MOD.PatchedZip.open(p1, "0.1.0-dev.1", expected_assets=want, expected_kind="app")
            self.assertTrue(patched.patched)
            self.assertEqual(patched.manifest["schema"], 4)
            self.assertEqual(patched.manifest["kind"], "app")

            prt = make_gzl(Path(tmp) / "rt.gzl", version="0.1.0", schema=3, kind="runtime")
            with self.assertRaises(MOD.Failure):
                MOD.PatchedZip.open(prt, "0.1.0-dev.1", expected_assets=want, expected_kind="app")


class FourStepUploadTests(unittest.TestCase):
    def setUp(self):
        self.part_size = 512
        self.lock = threading.Lock()
        self.oidc_calls = 0
        self.submit_calls = 0
        self.force_incomplete = True
        self.parts: dict[tuple[str, int], bytes] = {}
        self.registered: list[dict] = []
        self.art_sha = ""

        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def send_json(self, status: int, data: dict):
                raw = json.dumps(data).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def read_body(self) -> bytes:
                n = int(self.headers.get("Content-Length") or "0")
                return self.rfile.read(n) if n else b""

            def do_GET(self):
                if self.path.startswith("/oidc"):
                    with outer.lock:
                        outer.oidc_calls += 1
                    self.send_json(200, {"value": "oidc_jwt_token"})
                    return
                if self.path.endswith("/releases/v0.2.4-dev.9"):
                    self.send_json(200, {"status": "ready", "visibility": "published"})
                    return
                self.send_json(404, {"error": {"code": "not_found", "message": self.path}})

            def do_POST(self):
                raw = self.read_body()
                body = json.loads(raw) if raw else {}
                auth = self.headers.get("Authorization")
                if self.path == "/api/v1/hosted/inspect":
                    self.send_json(
                        200,
                        {
                            "hosted": "gizlet.io/alice/demo",
                            "files": ["store/icon.png"],
                            "packages": [{"target": "aarch64-unknown-linux-gnu", "tier": "lite"}],
                        },
                    )
                    return
                if self.path == "/api/v1/gizlets/gizlet.io/alice/demo/builds":
                    if auth != "Bearer oidc_jwt_token":
                        self.send_json(401, {"error": {"code": "unauthorized", "message": "expected oidc"}})
                        return
                    outer.art_sha = body["art"][0]["sha256"]
                    self.send_json(
                        201,
                        {
                            "build": 9,
                            "version": "0.2.4-dev.9",
                            "tag": "v0.2.4-dev.9",
                            "status": "reserved",
                            "part_size": outer.part_size,
                            "upload_token": "gzu_upload_tok_9",
                            "missing_art": [{"sha256": outer.art_sha, "size": body["art"][0]["size"], "parts": 1}],
                        },
                    )
                    return
                if self.path == "/api/v1/gizlets/gizlet.io/alice/demo/builds/9/submit":
                    if auth != "Bearer gzu_upload_tok_9":
                        self.send_json(401, {"error": {"code": "unauthorized", "message": "expected upload_token"}})
                        return
                    with outer.lock:
                        outer.submit_calls += 1
                        if outer.force_incomplete:
                            outer.force_incomplete = False
                            pkg = outer.registered[0]
                            parts = max(1, (pkg["size"] + outer.part_size - 1) // outer.part_size)
                            self.send_json(
                                409,
                                {
                                    "error": {
                                        "code": "incomplete",
                                        "message": "1 blob missing",
                                        "missing": [{"sha256": pkg["sha256"], "size": pkg["size"], "parts": parts}],
                                    }
                                },
                            )
                            return
                    self.send_json(
                        202,
                        {
                            "build": 9,
                            "tag": "v0.2.4-dev.9",
                            "status": "checking",
                            "status_url": f"http://127.0.0.1:{outer.port}/api/v1/gizlets/gizlet.io/alice/demo/releases/v0.2.4-dev.9",
                            "share_url": "https://gizlet.io/alice/demo",
                        },
                    )
                    return
                self.send_json(404, {"error": {"code": "not_found", "message": self.path}})

            def do_PUT(self):
                raw = self.read_body()
                auth = self.headers.get("Authorization")
                if auth != "Bearer gzu_upload_tok_9":
                    self.send_json(401, {"error": {"code": "unauthorized", "message": "expected upload_token"}})
                    return
                if self.path == "/api/v1/gizlets/gizlet.io/alice/demo/builds/9/packages":
                    body = json.loads(raw)
                    outer.registered = body["packages"]
                    missing = [{"sha256": outer.art_sha, "size": 16, "parts": 1}]
                    for pkg in body["packages"]:
                        parts = max(1, (pkg["size"] + outer.part_size - 1) // outer.part_size)
                        missing.append({"sha256": pkg["sha256"], "size": pkg["size"], "parts": parts})
                    self.send_json(200, {"build": 9, "status": "uploading", "part_size": outer.part_size, "missing": missing})
                    return
                if "/builds/9/blobs/" in self.path:
                    tail = self.path.split("/builds/9/blobs/", 1)[1]
                    sha, part_s = tail.split("/", 1)
                    with outer.lock:
                        outer.parts[(sha, int(part_s))] = raw
                    self.send_json(201, {"sha256": sha, "size": len(raw)})
                    return
                self.send_json(404, {"error": {"code": "not_found", "message": self.path}})

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def test_four_step_oidc_upload_with_incomplete_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            pkgs = Path(tmp) / "pkgs"
            (root / "store").mkdir(parents=True)
            pkgs.mkdir()
            (root / "store" / "icon.png").write_bytes(b"0123456789abcdef")
            (root / "gizlet.toml").write_text(
                'id = "io.gizlet.hosted-ci-demo"\nname = "Demo"\nversion = "0.2.4"\nicon = "store/icon.png"\n'
                'hosted = "gizlet.io/alice/demo"\n\n'
                '[[packages]]\ntarget = "aarch64-unknown-linux-gnu"\ntier = "lite"\nentry = "bin/game"\n',
                encoding="utf-8",
            )
            make_gzl(pkgs / "demo.gzl", version="0.2.4")
            output_file = Path(tmp) / "github_output"
            summary_file = Path(tmp) / "github_summary"

            keys = (
                "ACTIONS_ID_TOKEN_REQUEST_URL",
                "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
                "GITHUB_OUTPUT",
                "GITHUB_STEP_SUMMARY",
            )
            old_env = {k: os.environ.get(k) for k in keys}
            try:
                os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"] = f"http://127.0.0.1:{self.port}/oidc"
                os.environ["ACTIONS_ID_TOKEN_REQUEST_TOKEN"] = "req_bearer"
                os.environ["GITHUB_OUTPUT"] = str(output_file)
                os.environ["GITHUB_STEP_SUMMARY"] = str(summary_file)

                rc = MOD.main([
                    "--project", str(root),
                    "--packages", str(pkgs),
                    "--site", f"http://127.0.0.1:{self.port}",
                ])
                self.assertEqual(rc, 0)
                self.assertEqual(self.oidc_calls, 1)
                self.assertEqual(self.submit_calls, 2)
                pkg = self.registered[0]
                assembled = b"".join(
                    data for (sha, _), data in sorted(self.parts.items(), key=lambda kv: kv[0][1]) if sha == pkg["sha256"]
                )
                self.assertEqual(hashlib.sha256(assembled).hexdigest(), pkg["sha256"])
                with zipfile.ZipFile(io.BytesIO(assembled)) as z:
                    self.assertEqual(json.loads(z.read("manifest.json"))["version"], "0.2.4-dev.9")
                outputs = output_file.read_text(encoding="utf-8")
                self.assertIn("build=9\n", outputs)
                self.assertIn("tag=v0.2.4-dev.9\n", outputs)
                self.assertIn("version=0.2.4-dev.9\n", outputs)
            finally:
                for k, v in old_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v


class SplitAssetUploadTests(unittest.TestCase):
    def setUp(self):
        self.part_size = 512
        self.lock = threading.Lock()
        self.stage1_bodies: list[dict] = []
        self.registered: list[dict] = []
        self.parts: dict[tuple[str, int], bytes] = {}
        self.dedup_shas: set[str] = set()
        self.reusable_assets: dict[str, dict] = {}
        self.force_incomplete_sha: str | None = None
        self.inspect_response: dict = {}

        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def send_json(self, status: int, data: dict):
                raw = json.dumps(data).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def read_body(self) -> bytes:
                n = int(self.headers.get("Content-Length") or "0")
                return self.rfile.read(n) if n else b""

            def do_GET(self):
                if self.path.startswith("/oidc"):
                    self.send_json(200, {"value": "oidc_jwt_token"})
                    return
                if self.path.endswith("/releases/v0.2.4-dev.15"):
                    self.send_json(200, {"status": "ready", "visibility": "published"})
                    return
                self.send_json(404, {"error": {"code": "not_found", "message": self.path}})

            def do_POST(self):
                raw = self.read_body()
                body = json.loads(raw) if raw else {}
                auth = self.headers.get("Authorization")
                if self.path == "/api/v1/hosted/inspect":
                    self.send_json(200, outer.inspect_response)
                    return
                if self.path == "/api/v1/gizlets/gizlet.io/alice/demo/builds":
                    if auth != "Bearer oidc_jwt_token":
                        self.send_json(401, {"error": {"code": "unauthorized", "message": "expected oidc"}})
                        return
                    with outer.lock:
                        outer.stage1_bodies.append(body)
                        outer.stage1_blobs = {}
                        for a in body.get("art") or []:
                            outer.stage1_blobs[a["sha256"]] = a["size"]
                        resolved = []
                        missing_assets = []
                        decl_by_name = {a["name"]: a for a in outer.inspect_response.get("assets") or []}
                        for item in body.get("assets") or []:
                            decl = decl_by_name[item["name"]]
                            if item.get("reuse"):
                                prev = outer.reusable_assets[item["name"]]
                                resolved.append({
                                    "name": decl["name"],
                                    "mount": decl["mount"],
                                    "file": decl["file"],
                                    "size": prev["size"],
                                    "sha256": prev["sha256"],
                                    "reused": True,
                                })
                            else:
                                outer.stage1_blobs[item["sha256"]] = item["size"]
                                resolved.append({
                                    "name": decl["name"],
                                    "mount": decl["mount"],
                                    "file": decl["file"],
                                    "size": item["size"],
                                    "sha256": item["sha256"],
                                    "reused": False,
                                })
                                if item["sha256"] not in outer.dedup_shas:
                                    parts = max(1, (item["size"] + outer.part_size - 1) // outer.part_size)
                                    missing_assets.append({"sha256": item["sha256"], "size": item["size"], "parts": parts})
                    self.send_json(
                        201,
                        {
                            "build": 15,
                            "version": "0.2.4-dev.15",
                            "tag": "v0.2.4-dev.15",
                            "status": "reserved",
                            "part_size": outer.part_size,
                            "upload_token": "gzu_upload_tok_15",
                            "resolved_assets": resolved,
                            "missing_art": [],
                            "missing_assets": missing_assets,
                        },
                    )
                    return
                if self.path == "/api/v1/gizlets/gizlet.io/alice/demo/builds/15/submit":
                    if auth != "Bearer gzu_upload_tok_15":
                        self.send_json(401, {"error": {"code": "unauthorized", "message": "expected upload_token"}})
                        return
                    with outer.lock:
                        if outer.force_incomplete_sha:
                            sha = outer.force_incomplete_sha
                            outer.force_incomplete_sha = None
                            size = outer.stage1_blobs[sha]
                            parts = max(1, (size + outer.part_size - 1) // outer.part_size)
                            self.send_json(
                                409,
                                {
                                    "error": {
                                        "code": "incomplete",
                                        "message": "1 asset blob missing",
                                        "missing": [{"sha256": sha, "size": size, "parts": parts}],
                                    }
                                },
                            )
                            return
                    self.send_json(
                        202,
                        {
                            "build": 15,
                            "tag": "v0.2.4-dev.15",
                            "status": "checking",
                            "status_url": f"http://127.0.0.1:{outer.port}/api/v1/gizlets/gizlet.io/alice/demo/releases/v0.2.4-dev.15",
                            "share_url": "https://gizlet.io/alice/demo",
                        },
                    )
                    return
                self.send_json(404, {"error": {"code": "not_found", "message": self.path}})

            def do_PUT(self):
                raw = self.read_body()
                auth = self.headers.get("Authorization")
                if auth != "Bearer gzu_upload_tok_15":
                    self.send_json(401, {"error": {"code": "unauthorized", "message": "expected upload_token"}})
                    return
                if self.path == "/api/v1/gizlets/gizlet.io/alice/demo/builds/15/packages":
                    body = json.loads(raw)
                    outer.registered = body["packages"]
                    missing = []
                    for sha, size in outer.stage1_blobs.items():
                        if sha not in outer.dedup_shas:
                            parts = max(1, (size + outer.part_size - 1) // outer.part_size)
                            missing.append({"sha256": sha, "size": size, "parts": parts})
                    for pkg in body["packages"]:
                        if pkg["sha256"] not in outer.dedup_shas:
                            parts = max(1, (pkg["size"] + outer.part_size - 1) // outer.part_size)
                            missing.append({"sha256": pkg["sha256"], "size": pkg["size"], "parts": parts})
                    self.send_json(200, {"build": 15, "status": "uploading", "part_size": outer.part_size, "missing": missing})
                    return
                if "/builds/15/blobs/" in self.path:
                    tail = self.path.split("/builds/15/blobs/", 1)[1]
                    sha, part_s = tail.split("/", 1)
                    with outer.lock:
                        outer.parts[(sha, int(part_s))] = raw
                    self.send_json(201, {"sha256": sha, "size": len(raw)})
                    return
                self.send_json(404, {"error": {"code": "not_found", "message": self.path}})

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def _run_upload(self, root: Path, pkgs: Path, extra_args: list[str] | None = None) -> tuple[int, str, str]:
        output_file = root.parent / "github_output"
        summary_file = root.parent / "github_summary"
        keys = (
            "ACTIONS_ID_TOKEN_REQUEST_URL",
            "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
            "GITHUB_OUTPUT",
            "GITHUB_STEP_SUMMARY",
        )
        old_env = {k: os.environ.get(k) for k in keys}
        try:
            os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"] = f"http://127.0.0.1:{self.port}/oidc"
            os.environ["ACTIONS_ID_TOKEN_REQUEST_TOKEN"] = "req_bearer"
            os.environ["GITHUB_OUTPUT"] = str(output_file)
            os.environ["GITHUB_STEP_SUMMARY"] = str(summary_file)
            argv = [
                "--project", str(root),
                "--packages", str(pkgs),
                "--site", f"http://127.0.0.1:{self.port}",
                *(extra_args or []),
            ]
            rc = MOD.main(argv)
            outputs = output_file.read_text(encoding="utf-8") if output_file.is_file() else ""
            summary = summary_file.read_text(encoding="utf-8") if summary_file.is_file() else ""
            return rc, outputs, summary
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def _write_project(self, root: Path, *, mount: str | None = "assets", mixed_targets: bool = False) -> None:
        (root / "store").mkdir(parents=True, exist_ok=True)
        (root / "store" / "icon.png").write_bytes(b"0123456789abcdef")
        mount_line = f'mount = "{mount}"\n' if mount is not None else ""
        extra_pkg = (
            '\n[[packages]]\ntarget = "x86_64-pc-windows-msvc"\ntier = "full"\nentry = "bin/game.exe"\n'
            if mixed_targets
            else ""
        )
        (root / "gizlet.toml").write_text(
            'id = "io.gizlet.hosted-ci-demo"\nname = "Demo"\nversion = "0.2.4"\nkind = "app"\n'
            'icon = "store/icon.png"\nhosted = "gizlet.io/alice/demo"\n\n'
            f'[[assets]]\nname = "common"\n{mount_line}\n'
            '[[packages]]\ntarget = "aarch64-unknown-linux-gnu"\ntier = "lite"\nentry = "bin/game"\n'
            'assets = ["common"]\n'
            + extra_pkg,
            encoding="utf-8",
        )

    def test_first_upload_with_local_gzla_and_mixed_packages(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, pkgs = Path(tmp) / "repo", Path(tmp) / "pkgs"
            pkgs.mkdir()
            self._write_project(root, mount="assets", mixed_targets=True)
            self.inspect_response = {
                "id": "io.gizlet.hosted-ci-demo",
                "kind": "app",
                "hosted": "gizlet.io/alice/demo",
                "files": ["store/icon.png"],
                "assets": [{"name": "common", "mount": "assets", "file": "io.gizlet.hosted-ci-demo-assets-common.gzla"}],
                "packages": [
                    {"target": "aarch64-unknown-linux-gnu", "tier": "lite", "assets": ["common"]},
                    {"target": "x86_64-pc-windows-msvc", "tier": "full"},
                ],
            }
            gzla = make_gzla(pkgs / "io.gizlet.hosted-ci-demo-assets-common.gzla", name="common", mount="assets")
            gzla_bytes = gzla.read_bytes()
            gzla_sha = hashlib.sha256(gzla_bytes).hexdigest()
            make_gzl(pkgs / "linux.gzl", version="0.2.4", target="aarch64-unknown-linux-gnu", tier="lite", schema=2)
            make_gzl(pkgs / "win.gzl", version="0.2.4", target="x86_64-pc-windows-msvc", tier="full", schema=2)

            rc, _, summary = self._run_upload(root, pkgs)
            self.assertEqual(rc, 0)
            self.assertEqual(
                self.stage1_bodies[0]["assets"],
                [{"name": "common", "size": len(gzla_bytes), "sha256": gzla_sha}],
            )
            uploaded_gzla = b"".join(
                data for (sha, _), data in sorted(self.parts.items(), key=lambda kv: kv[0][1]) if sha == gzla_sha
            )
            self.assertEqual(uploaded_gzla, gzla_bytes)

            by_target = {p["target"]: p for p in self.registered}
            linux_raw = b"".join(
                data
                for (sha, _), data in sorted(self.parts.items(), key=lambda kv: kv[0][1])
                if sha == by_target["aarch64-unknown-linux-gnu"]["sha256"]
            )
            with zipfile.ZipFile(io.BytesIO(linux_raw)) as z:
                m = json.loads(z.read("manifest.json"))
                self.assertEqual(m["schema"], 4)
                self.assertEqual(m["version"], "0.2.4-dev.15")
                self.assertEqual(
                    m["assets"],
                    [{"name": "common", "mount": "assets", "size": len(gzla_bytes), "sha256": gzla_sha}],
                )
            win_raw = b"".join(
                data
                for (sha, _), data in sorted(self.parts.items(), key=lambda kv: kv[0][1])
                if sha == by_target["x86_64-pc-windows-msvc"]["sha256"]
            )
            with zipfile.ZipFile(io.BytesIO(win_raw)) as z:
                m = json.loads(z.read("manifest.json"))
                self.assertEqual(m["schema"], 2)
                self.assertNotIn("assets", m)
            self.assertIn("| Assets | 1 uploaded (", summary)

    def test_unchanged_local_gzla_is_deduped_with_zero_upload(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, pkgs = Path(tmp) / "repo", Path(tmp) / "pkgs"
            pkgs.mkdir()
            self._write_project(root, mount="assets")
            self.inspect_response = {
                "id": "io.gizlet.hosted-ci-demo",
                "kind": "app",
                "hosted": "gizlet.io/alice/demo",
                "files": ["store/icon.png"],
                "assets": [{"name": "common", "mount": "assets", "file": "io.gizlet.hosted-ci-demo-assets-common.gzla"}],
                "packages": [{"target": "aarch64-unknown-linux-gnu", "tier": "lite", "assets": ["common"]}],
            }
            gzla = make_gzla(pkgs / "io.gizlet.hosted-ci-demo-assets-common.gzla", name="common", mount="assets")
            gzla_sha = hashlib.sha256(gzla.read_bytes()).hexdigest()
            self.dedup_shas.add(gzla_sha)
            make_gzl(pkgs / "linux.gzl", version="0.2.4")

            rc, _, summary = self._run_upload(root, pkgs)
            self.assertEqual(rc, 0)
            self.assertFalse(any(sha == gzla_sha for sha, _ in self.parts))
            self.assertIn("| Assets | 1 reused (", summary)
            self.assertIn("0 B uploaded", summary)

    def test_reuse_assets_flag_omits_local_gzla_and_stamps_root_mount(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, pkgs = Path(tmp) / "repo", Path(tmp) / "pkgs"
            pkgs.mkdir()
            self._write_project(root, mount=None)
            reused_sha = "d" * 64
            self.reusable_assets["common"] = {"size": 65536, "sha256": reused_sha}
            self.inspect_response = {
                "id": "io.gizlet.hosted-ci-demo",
                "kind": "app",
                "hosted": "gizlet.io/alice/demo",
                "files": ["store/icon.png"],
                "assets": [{"name": "common", "mount": "", "file": "io.gizlet.hosted-ci-demo-assets-common.gzla"}],
                "packages": [{"target": "aarch64-unknown-linux-gnu", "tier": "lite", "assets": ["common"]}],
            }
            make_gzl(pkgs / "linux.gzl", version="0.2.4")

            rc, _, summary = self._run_upload(root, pkgs, extra_args=["--reuse-assets"])
            self.assertEqual(rc, 0)
            self.assertEqual(self.stage1_bodies[0]["assets"], [{"name": "common", "reuse": True}])
            self.assertFalse(any(sha == reused_sha for sha, _ in self.parts))
            pkg_sha = self.registered[0]["sha256"]
            pkg_raw = b"".join(
                data for (sha, _), data in sorted(self.parts.items(), key=lambda kv: kv[0][1]) if sha == pkg_sha
            )
            with zipfile.ZipFile(io.BytesIO(pkg_raw)) as z:
                m = json.loads(z.read("manifest.json"))
                self.assertEqual(m["schema"], 4)
                self.assertEqual(m["assets"], [{"name": "common", "mount": "", "size": 65536, "sha256": reused_sha}])
            self.assertIn("| Assets | 1 reused (64.0 KiB, 0 B uploaded)", summary)

    def test_incomplete_retry_uploads_missing_gzla_blob(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, pkgs = Path(tmp) / "repo", Path(tmp) / "pkgs"
            pkgs.mkdir()
            self._write_project(root, mount=None)
            self.inspect_response = {
                "id": "io.gizlet.hosted-ci-demo",
                "kind": "app",
                "hosted": "gizlet.io/alice/demo",
                "files": ["store/icon.png"],
                "assets": [{"name": "common", "mount": "", "file": "io.gizlet.hosted-ci-demo-assets-common.gzla"}],
                "packages": [{"target": "aarch64-unknown-linux-gnu", "tier": "lite", "assets": ["common"]}],
            }
            # Omit mount in asset.json to verify default "" works end-to-end.
            gzla = make_gzla(pkgs / "io.gizlet.hosted-ci-demo-assets-common.gzla", name="common", mount=None)
            gzla_bytes = gzla.read_bytes()
            gzla_sha = hashlib.sha256(gzla_bytes).hexdigest()
            self.dedup_shas.add(gzla_sha)
            self.force_incomplete_sha = gzla_sha
            make_gzl(pkgs / "linux.gzl", version="0.2.4")

            rc, _, summary = self._run_upload(root, pkgs)
            self.assertEqual(rc, 0)
            uploaded_gzla = b"".join(
                data for (sha, _), data in sorted(self.parts.items(), key=lambda kv: kv[0][1]) if sha == gzla_sha
            )
            self.assertEqual(uploaded_gzla, gzla_bytes)
            self.assertIn("| Assets | 1 uploaded (", summary)

    def test_missing_gzla_without_reuse_flag_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, pkgs = Path(tmp) / "repo", Path(tmp) / "pkgs"
            pkgs.mkdir()
            self._write_project(root, mount="assets")
            self.inspect_response = {
                "id": "io.gizlet.hosted-ci-demo",
                "kind": "app",
                "hosted": "gizlet.io/alice/demo",
                "files": ["store/icon.png"],
                "assets": [{"name": "common", "mount": "assets", "file": "io.gizlet.hosted-ci-demo-assets-common.gzla"}],
                "packages": [{"target": "aarch64-unknown-linux-gnu", "tier": "lite", "assets": ["common"]}],
            }
            make_gzl(pkgs / "linux.gzl", version="0.2.4")

            rc, _, summary = self._run_upload(root, pkgs)
            self.assertEqual(rc, 1)
            self.assertEqual(self.stage1_bodies, [])
            self.assertIn("--reuse-assets", summary)

    def test_asset_pack_meta_validation_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            bad_cases = [
                ("version.gzla", {"asset_json": {"schema": 1, "id": "io.gizlet.x", "name": "common", "version": "1.0.0"}}),
                ("schema2.gzla", {"asset_json": {"schema": 2, "id": "io.gizlet.x", "name": "common"}}),
                ("bool_schema.gzla", {"asset_json": {"schema": True, "id": "io.gizlet.x", "name": "common"}}),
                ("no_checksums.gzla", {"include_checksums": False}),
                ("manifest_inside.gzla", {"files": {"sub/manifest.json": b"{}"}}),
                ("gizlet_dir.gzla", {"files": {".gizlet/evil": b"x"}}),
            ]
            for filename, kwargs in bad_cases:
                p = make_gzla(t / filename, **kwargs)
                with self.assertRaises(MOD.Failure, msg=filename):
                    MOD.read_asset_pack_meta(p)

            ok = make_gzla(t / "ok.gzla", app_id="io.gizlet.x", name="pack_1.0-a", mount=None)
            self.assertEqual(MOD.read_asset_pack_meta(ok), {"id": "io.gizlet.x", "name": "pack_1.0-a", "mount": ""})


if __name__ == "__main__":
    unittest.main()
