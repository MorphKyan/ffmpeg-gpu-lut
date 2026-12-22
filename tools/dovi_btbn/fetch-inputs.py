#!/usr/bin/env python3
# SPDX-License-Identifier: LGPL-2.1-or-later
"""Fetch only the verified, public inputs needed by the linux64-gpl SDK profile."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

REPO = "ffmpeg-builds/ffmpeg-builds/linux64-gpl"
REGISTRY = f"https://ghcr.io/v2/{REPO}"
MANIFEST = "913c8efb36c289e91efd655d21fe510fc654a26b364fcaf98d38a17e9a2be96d"
# Digests, compressed sizes and allowed archive members. No image entrypoint is run.
LAYERS = {
    "45a7116848d8febde65e17f06d1778f6da23e859f88d2df9ab593d3b861966bd": (140884800, "opt/ct-ng"),
    "0330cd4caca355dfa7cb3ff6a47d63d354fb58f3280a4a127e66f9804a526be1": (151889321, "opt/ffbuild"),
    "054dac6f75229e8598d2fb55a3c51d30b1bac78261560c0e12a5af4c3c6dffd9": (4198748, "usr/bin/glslc"),
}
ZVBI = "bca620ab670328ad732d161e4ce8d9d9fc832533cb7440e98c50e112b805ac5e"
ZVBI_URL = "https://archive.ubuntu.com/ubuntu/pool/universe/z/zvbi/zvbi_0.2.44.orig.tar.gz"


class HTTPSRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urlsplit(newurl).scheme != "https":
            raise ValueError("an HTTPS download attempted a non-HTTPS redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def verified(path, digest, size):
    if path.stat().st_size != size:
        raise ValueError(f"size mismatch: {path.name}")
    with path.open("rb") as src:
        if hashlib.file_digest(src, "sha256").hexdigest() != digest:
            raise ValueError(f"SHA-256 mismatch: {path.name}")


def obtain(cache, url, digest, size, offline):
    target = cache / digest
    if target.is_file():
        verified(target, digest, size)
        return target
    if offline:
        raise FileNotFoundError(f"missing verified input {digest} in --offline cache")
    http = build_opener(HTTPSRedirect())
    req = Request(url, headers={"Accept": "application/vnd.oci.image.manifest.v1+json, */*"})
    if urlsplit(url).hostname == "ghcr.io":
        query = urlencode({"service": "ghcr.io", "scope": f"repository:{REPO}:pull"})
        with http.open("https://ghcr.io/token?" + query, timeout=45) as response:
            token = json.load(response)["token"]
        # Anonymous public pull ticket. Not written to disk or forwarded to CDN redirects.
        req.add_unredirected_header("Authorization", "Bearer " + token)
    print(f"Fetching {digest} ({size:,} bytes)", flush=True)
    with tempfile.TemporaryDirectory(dir=cache) as scratch:
        part = Path(scratch) / "download"
        with http.open(req, timeout=60) as src, part.open("wb") as dst:
            # Bound bytes on disk even if a mirror ignores Content-Length.
            remaining = size
            while remaining:
                chunk = src.read(min(1 << 20, remaining))
                if not chunk:
                    break
                dst.write(chunk)
                remaining -= len(chunk)
            if src.read(1):
                raise ValueError("response exceeds locked size")
        verified(part, digest, size)
        os.replace(part, target)
    return target


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("cache", type=Path, help="content-addressed download cache (files named by SHA-256)")
    p.add_argument("output", type=Path, help="new SDK extraction directory, must not exist")
    p.add_argument("--offline", action="store_true", help="require previously verified downloads")
    args = p.parse_args()
    cache = args.cache.resolve()
    cache.mkdir(parents=True, exist_ok=True)
    snapshot = obtain(cache, REGISTRY + "/manifests/sha256:" + MANIFEST, MANIFEST, 3536, args.offline)
    manifest = json.loads(snapshot.read_bytes())
    contents = {v["digest"]: v for v in manifest["layers"]}
    archives = []
    for digest, (size, member) in LAYERS.items():
        obj = contents["sha256:" + digest]
        if obj["size"] != size or not obj["mediaType"].endswith("tar+gzip"):
            raise ValueError(f"unexpected layer descriptor: {member}")
        blob = obtain(cache, REGISTRY + "/blobs/sha256:" + digest, digest, size, args.offline)
        archives.append((blob, member))
    archives.append((obtain(cache, ZVBI_URL, ZVBI, 942350, args.offline), "zvbi-0.2.44"))
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=False)
    for blob, member in archives:
        subprocess.run(["tar", "--no-same-owner", "-xzf", str(blob), "-C", str(out), "--", member], check=True)
    print(f"Prepared pinned build inputs under {out}")


if __name__ == "__main__":
    main()
