#!/usr/bin/env python3
# SPDX-License-Identifier: LGPL-2.1-or-later
"""Read two local FFmpeg inventories. Emit JSON; fail on any lost feature or missing archive capability."""
import argparse
import json
from pathlib import Path
import re
import subprocess
import sys

CODEC = r"^\s*[VAS][.A-Z]{5}\s+([^\s=]+)\s"
FORMAT = r"^\s*[DEd]{1,3}\s+([^=\s]+)\s"
NAMES = r"^([a-zA-Z0-9_]+)$"
GROUPS = {"encoders": CODEC, "decoders": CODEC, "filters": r"^\s*[A-Z.]{2,3}\s+(\S+)\s+\S+->\S+\s",
          "muxers": FORMAT, "demuxers": FORMAT, "devices": FORMAT, "bsfs": NAMES, "hwaccels": NAMES,
          "pix_fmts": r"^[.A-Z]{5}\s+([^=\s]+)\s+\d", "protocols": None}
REQUIRED = {"filters": {"lut3d_fp32_cuda"}, "encoders": {"av1_nvenc"}, "decoders": {"hevc", "libdav1d"},
            "hwaccels": {"cuda"}, "muxers": {"mp4"}, "demuxers": {"mov"}}


def names(group, text):
    if group == "protocols":
        found, section = set(), None
        for raw in text.splitlines():
            if raw in ("Input:", "Output:"):
                section = raw[:-1].lower()
            elif section and raw.startswith("  "):
                found.add(section + ":" + raw.strip())
        return found
    return {name for value in re.findall(GROUPS[group], text, re.MULTILINE) for name in value.split(",")}


def capabilities(exe):
    result = {}
    for group in GROUPS:
        proc = subprocess.run([exe, "-hide_banner", "-" + group], check=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30, text=True)
        value = names(group, proc.stdout)
        if not value:
            raise ValueError(f"empty inventory for {exe}: {group}")
        result[group] = value
    return result


def read_profile(path):
    with path.open(encoding="utf-8") as file:
        data = json.load(file)
    if not isinstance(data, dict):
        raise ValueError("reference profile must be an object")
    cfg, caps = data.get("configure_flags"), data.get("capabilities")
    flag = re.compile(r"--(?:enable|disable)-[A-Za-z0-9_][A-Za-z0-9_.+-]*(?:=[A-Za-z0-9_.,:+-]+)?")
    if (not isinstance(cfg, list) or not cfg or
            any(not isinstance(item, str) or not flag.fullmatch(item) for item in cfg)):
        raise ValueError("invalid reference feature flags; only literal --enable/--disable selections are accepted")
    if (not isinstance(caps, dict) or set(caps) != set(GROUPS) or
            any(not isinstance(v, list) or not v or any(not isinstance(x, str) for x in v)
                for v in caps.values())):
        raise ValueError("incomplete reference capability inventory")
    return cfg, {k: set(v) for k, v in caps.items()}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--reference-profile", type=Path, help="pinned reference JSON instead of a baseline binary")
    mode.add_argument("--print-configure-flags", type=Path, help="emit validated literal profile flags and exit")
    ap.add_argument("binaries", nargs="*", metavar="FFMPEG", help="OLD NEW, or just NEW with --reference-profile")
    args = ap.parse_args()
    if args.print_configure_flags:
        if args.binaries:
            ap.error("--print-configure-flags does not accept binary paths")
        print(*read_profile(args.print_configure_flags)[0], sep="\n")
        return 0
    if len(args.binaries) != (1 if args.reference_profile else 2):
        ap.error("provide OLD NEW or --reference-profile FILE NEW")
    candidate = args.binaries[-1]
    a = read_profile(args.reference_profile)[1] if args.reference_profile else capabilities(args.binaries[0])
    b = capabilities(candidate)
    report = {g: {"before": len(a[g]), "after": len(b[g]), "lost": sorted(a[g] - b[g]),
                  "added": sorted(b[g] - a[g]), "missing_required": sorted(REQUIRED.get(g, set()) - b[g])}
              for g in GROUPS}
    # 'ffmpeg -h' can exit with zero on unrecognized options. Check actual private names.
    for name, opt in (("encoder=av1_nvenc", "-dolbyvision"), ("muxer=mp4", "-mdta_exclude")):
        proc = subprocess.run([candidate, "-hide_banner", "-h", name], capture_output=True,
                              text=True, check=True, timeout=30)
        if opt not in proc.stdout:
            report.setdefault("archive_options", {"lost": [], "missing_required": []})["missing_required"].append(opt)
    print(json.dumps(report, indent=2))
    return int(any(section["lost"] or section["missing_required"] for section in report.values()))


if __name__ == "__main__":
    sys.exit(main())
