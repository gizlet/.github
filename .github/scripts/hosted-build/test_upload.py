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
import tempfile
import threading
import unittest
import zipfile
import zlib

SCRIPT = Path(__file__).with_name("upload.py")
SPEC = importlib.util.spec_from_file_location("hosted_build_upload", SCRIPT)
assert SPEC and SPEC.loader
MOD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MOD)


def make_gzl(
    path: Path,
    *,
    version: str = "0.2.4",
    target: str = "aarch64-unknown-linux-gnu",
    tier: str = "lite",
    extra_files: int = 0,
    with_data_descriptor: bool = False,
) -> Path:
    manifest = {
        "schema": 2,
        "kind": "app",
        "id": "io.gizlet.hosted-ci-demo",
        "name": "Hosted CI 测试",
        "version": version,
        "runtime": 1,
        "target": target,
        "tier": tier,
        "entry": "bin/game",
    }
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


if __name__ == "__main__":
    unittest.main()
