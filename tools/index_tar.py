#!/usr/bin/env python3
"""Write a game_installer.json for an archive that is already on a release.

Listing a tar needs no disk: `tar -t --block-number` reads the stream and prints
each member with the block it starts on, so the parts can be piped through one at
a time and the layout written out. Sixteen thousand members of a 200 GB pack cost
network and a little CPU, and nothing is extracted.

    index_tar.py --title "Forza Horizon 6" --out game_installer.json \
        https://github.com/OWNER/REPO/releases/download/TAG/slice00 \
        https://github.com/OWNER/REPO/releases/download/TAG/slice01 ...

The result is the same shape pack_game writes: parts with sizes, every member
with its path, size and offset inside the archive, and which part holds it.
"""

import argparse
import json
import re
import subprocess
import sys
import urllib.request

BLOCK = 512
LISTING = re.compile(r"^block (\d+): (\S+)\s+\S+\s+(\d+)\s+\S+\s+\S+\s+(.*)$")


def part_size(url):
    request = urllib.request.Request(url, method="HEAD")
    with urllib.request.urlopen(request) as response:
        length = response.headers.get("Content-Length")
    if length is None:
        raise SystemExit(f"no Content-Length for {url}; pass --part-size")
    return int(length)


def stream(url, sink):
    with urllib.request.urlopen(url) as response:
        while True:
            chunk = response.read(1 << 20)
            if not chunk:
                break
            sink.write(chunk)
    sink.flush()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--title", required=True, help="game title recorded in the manifest")
    parser.add_argument("--out", required=True, help="where to write game_installer.json")
    parser.add_argument("--version", default="", help="target version, for a pack that has one")
    parser.add_argument("--part-size", type=int, default=0, help="assume this size for every part")
    parser.add_argument("urls", nargs="+", help="tar parts in order")
    args = parser.parse_args()

    names = [url.rstrip("/").rsplit("/", 1)[-1] for url in args.urls]
    sizes = []
    for url, name in zip(args.urls, names):
        sizes.append(args.part_size or part_size(url))
        print(f"  {name}  {sizes[-1]} bytes", file=sys.stderr)

    starts = []
    total = 0
    for size in sizes:
        starts.append(total)
        total += size

    tar = subprocess.Popen(
        ["tar", "-tv", "--block-number", "-f", "-"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    for url in args.urls:
        stream(url, tar.stdin)
    tar.stdin.close()

    structure = []
    symlinks = []
    for raw in tar.stdout:
        line = raw.decode("utf-8", "replace")
        match = LISTING.match(line.rstrip("\n"))
        if not match:
            continue
        block, mode, size, path = match.groups()
        offset = int(block) * BLOCK
        relative = path[2:] if path.startswith("./") else path
        if not relative or relative == ".":
            continue
        part = 0
        for index, start in enumerate(starts):
            if offset >= start:
                part = index
        if mode.startswith("l"):
            symlinks.append({"relative_path": relative, "target": ""})
            continue
        if mode.startswith("d"):
            continue
        structure.append(
            {
                "relative_path": relative,
                "size_bytes": int(size),
                "offset": offset,
                "part": part,
            }
        )

    code = tar.wait()
    if code != 0:
        raise SystemExit(f"tar exited with {code}")

    manifest = {
        "format": 4,
        "patch": bool(args.version),
        "target_version": args.version,
        "applies_to": "",
        "next": "",
        "removed": [],
        "update_base": "unknown",
        "game_title": args.title,
        "archive_bytes": total,
        "total_uncompressed_bytes": sum(item["size_bytes"] for item in structure),
        "archive_parts": [{"name": n, "size_bytes": s} for n, s in zip(names, sizes)],
        "symlinks": symlinks,
        "structure": structure,
    }
    with open(args.out, "w") as handle:
        json.dump(manifest, handle, indent=2)
    print(f"  {len(structure)} members, {len(sizes)} parts -> {args.out}", file=sys.stderr)


if __name__ == "__main__":
    main()
