#!/usr/bin/env python3
"""Turn a remote zip into tar parts and a game_installer.json, without unpacking it.

A zip is a container of independently compressed members, so every file can be
pulled on its own by byte range and inflated. This reads the central directory
from the tail of the file (a few hundred kilobytes), then streams members into a
tar that is cut into parts as it is written - one member and one part on disk at
a time, no matter how large the zip is.

The manifest is written as the tar goes: each member's offset is known the moment
it is written, so `game_installer.json` needs no second pass.

    zip_to_tar_parts.py --url https://.../Game.zip --title "Phantom Blade Zero" \
        --out-dir /tmp/parts --part-mb 1900 --upload-tag PBZ
"""

import argparse
import http.client
import json
import os
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import zlib

BLOCK = 512


def head_size(url):
    request = urllib.request.Request(url, method="HEAD")
    with urllib.request.urlopen(request) as response:
        return int(response.headers["Content-Length"])


class Fetcher:
    """Range requests over one keep-alive connection per thread."""

    def __init__(self, url):
        parsed = urllib.parse.urlsplit(url)
        self.https = parsed.scheme == "https"
        self.host = parsed.hostname
        self.port = parsed.port
        self.path = parsed.path + ("?" + parsed.query if parsed.query else "")
        self.local = threading.local()

    def _connection(self):
        connection = getattr(self.local, "connection", None)
        if connection is None:
            if self.https:
                connection = http.client.HTTPSConnection(self.host, self.port, timeout=60)
            else:
                connection = http.client.HTTPConnection(self.host, self.port, timeout=60)
            self.local.connection = connection
        return connection

    def get(self, start, end, attempts=6):
        for attempt in range(1, attempts + 1):
            try:
                connection = self._connection()
                connection.request("GET", self.path, headers={"Range": f"bytes={start}-{end}"})
                response = connection.getresponse()
                if response.status not in (200, 206):
                    raise IOError(f"HTTP {response.status}")
                data = response.read()
                if len(data) != end - start + 1:
                    raise IOError(f"short read {len(data)} != {end - start + 1}")
                return data
            except Exception as error:  # noqa: BLE001 - retried on purpose
                self.local.connection = None
                if attempt == attempts:
                    raise
                print(f"  range {start}-{end} failed ({error}), retry {attempt}", file=sys.stderr)
                time.sleep(min(30, attempt * 3))


def read_tail(fetcher, size, want=1 << 21):
    start = max(0, size - want)
    return start, fetcher.get(start, size - 1)


def parse_zip(tail_start, tail, size):
    """Return the central directory: [name, method, csize, usize, header_offset, flags]."""
    eocd = tail.rfind(b"PK\x05\x06")
    if eocd < 0:
        raise SystemExit("no end-of-central-directory record in the tail")
    (_, _, _, _, entries, cd_size, cd_offset, _) = struct.unpack("<IHHHHIIH", tail[eocd : eocd + 22])
    zip64 = tail.rfind(b"PK\x06\x06")
    if zip64 >= 0:
        fields = struct.unpack("<IQHHIIQQQQ", tail[zip64 : zip64 + 56])
        entries, cd_size, cd_offset = fields[7], fields[8], fields[9]
    return entries, cd_size, cd_offset


def read_central_directory(fetcher, cd_offset, cd_size, size):
    members = []
    position = 0
    data = fetcher.get(cd_offset, min(cd_offset + cd_size, size) - 1)
    while position + 46 <= len(data):
        if data[position : position + 4] != b"PK\x01\x02":
            break
        fields = struct.unpack("<IHHHHHHIIIHHHHHII", data[position : position + 46])
        flags, method, csize, usize = fields[3], fields[4], fields[8], fields[9]
        name_len, extra_len, comment_len = fields[10], fields[11], fields[12]
        offset = fields[16]
        name = data[position + 46 : position + 46 + name_len].decode("utf-8", "replace")
        extra = data[position + 46 + name_len : position + 46 + name_len + extra_len]

        if 0xFFFFFFFF in (csize, usize, offset) or csize == 0xFFFFFFFF:
            walk = 0
            while walk + 4 <= len(extra):
                tag, length = struct.unpack("<HH", extra[walk : walk + 4])
                payload = extra[walk + 4 : walk + 4 + length]
                if tag == 0x0001:
                    cursor = 0
                    if usize == 0xFFFFFFFF:
                        usize = struct.unpack("<Q", payload[cursor : cursor + 8])[0]
                        cursor += 8
                    if csize == 0xFFFFFFFF:
                        csize = struct.unpack("<Q", payload[cursor : cursor + 8])[0]
                        cursor += 8
                    if offset == 0xFFFFFFFF:
                        offset = struct.unpack("<Q", payload[cursor : cursor + 8])[0]
                        cursor += 8
                walk += 4 + length
        members.append((name, method, csize, usize, offset, flags))
        position += 46 + name_len + extra_len + comment_len
    return members


def local_data_start(fetcher, member):
    name, _, csize, _, offset, _ = member
    header = fetcher.get(offset, offset + 29)
    if header[:4] != b"PK\x03\x04":
        raise SystemExit(f"bad local header for {name}")
    name_len, extra_len = struct.unpack("<HH", header[26:30])
    return offset + 30 + name_len + extra_len


def tar_header(name, size, mode=0o644, mtime=0, typeflag=b"0"):
    header = bytearray(BLOCK)
    encoded = name.encode("utf-8")[:100]
    header[0 : len(encoded)] = encoded
    header[100:108] = b"0000644\x00"
    header[108:116] = b"0000000\x00"
    header[116:124] = b"0000000\x00"
    header[124:136] = f"{size:011o}\x00".encode()
    header[136:148] = f"{mtime:011o}\x00".encode()
    header[148:156] = b" " * 8
    header[156:157] = typeflag
    header[257:263] = b"ustar\x00"
    header[263:265] = b"00"
    checksum = sum(header)
    header[148:156] = f"{checksum:06o}\x00 ".encode()
    return bytes(header)


class PartWriter:
    """Cuts the tar stream into parts and hands each finished part to the uploader."""

    def __init__(self, out_dir, part_bytes, upload_tag, repo, prefix):
        self.out_dir = out_dir
        self.part_bytes = part_bytes
        self.upload_tag = upload_tag
        self.repo = repo
        self.prefix = prefix
        self.index = 0
        self.handle = None
        self.written = 0
        self.parts = []
        os.makedirs(out_dir, exist_ok=True)
        self._open()

    def _open(self):
        path = os.path.join(self.out_dir, f"{self.prefix}{self.index:04d}")
        self.handle = open(path, "wb")
        self.path = path
        self.index += 1
        self.written = 0

    def absolute(self):
        return sum(part["size_bytes"] for part in self.parts) + self.written

    def write(self, data):
        view = memoryview(data)
        while view:
            room = self.part_bytes - self.written
            if room <= 0:
                self._close()
                continue
            take = min(room, len(view))
            self.handle.write(view[:take])
            self.written += take
            view = view[take:]
        if self.written >= self.part_bytes:
            self._close()

    def _close(self):
        self.handle.close()
        size = os.path.getsize(self.path)
        name = os.path.basename(self.path)
        self.parts.append({"name": name, "size_bytes": size})
        print(f"  part {name}  {size} bytes", file=sys.stderr)
        if self.upload_tag:
            subprocess.run(
                ["gh", "release", "upload", self.upload_tag, self.path,
                 "--repo", self.repo, "--clobber"],
                check=True,
            )
            os.remove(self.path)
        self._open()

    def finish(self):
        if self.written:
            self._close()
        self.handle.close()
        if os.path.exists(self.path):
            os.remove(self.path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True)
    parser.add_argument("--title", required=True)
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--part-mb", type=int, default=1900)
    parser.add_argument("--prefix", default="game_data.tar.")
    parser.add_argument("--manifest", default="game_installer.json")
    parser.add_argument("--version", default="")
    parser.add_argument("--upload-tag", default="", help="release tag to upload parts to")
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--limit", type=int, default=0, help="stop after this many members")
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()

    fetcher = Fetcher(args.url)
    size = head_size(args.url)
    print(f"  source {size} bytes", file=sys.stderr)

    tail_start, tail = read_tail(fetcher, size)
    entries, cd_size, cd_offset = parse_zip(tail_start, tail, size)
    members = read_central_directory(fetcher, cd_offset, cd_size, size)
    print(f"  central directory: {len(members)} members", file=sys.stderr)
    if args.limit:
        members = members[: args.limit]

    writer = PartWriter(args.out_dir, args.part_mb * 1024 * 1024, args.upload_tag,
                       args.repo, args.prefix)
    structure = []
    symlinks = []
    total = 0

    for index, member in enumerate(members):
        name, method, csize, usize, _, _ = member
        if name.endswith("/"):
            continue
        data_start = local_data_start(fetcher, member)
        payload = fetcher.get(data_start, data_start + csize - 1) if csize else b""
        if method == 0:
            content = payload
        elif method == 8:
            content = zlib.decompress(payload, -15)
        else:
            raise SystemExit(f"unsupported compression method {method} for {name}")

        header = tar_header(name, len(content), mode=0o755 if name.lower().endswith(".exe") else 0o644)
        offset = writer.absolute()
        writer.write(header)
        writer.write(content)
        pad = (-len(content)) % BLOCK
        if pad:
            writer.write(b"\x00" * pad)
        structure.append(
            {
                "relative_path": name,
                "size_bytes": len(content),
                "offset": offset,
                "part": 0,
            }
        )
        total += len(content)
        if (index + 1) % 200 == 0:
            print(f"  {index + 1}/{len(members)} members, {total} bytes", file=sys.stderr)

    # the tar ends with two zero blocks
    writer.write(b"\x00" * (BLOCK * 2))
    writer.finish()

    # assign each member to the part its offset falls in
    bounds = []
    total_written = 0
    for part in writer.parts:
        total_written += part["size_bytes"]
        bounds.append(total_written)
    for item in structure:
        for index, end in enumerate(bounds):
            if item["offset"] < end:
                item["part"] = index
                break

    manifest = {
        "format": 4,
        "patch": bool(args.version),
        "target_version": args.version,
        "applies_to": "",
        "next": "",
        "removed": [],
        "update_base": "unknown",
        "game_title": args.title,
        "archive_bytes": sum(part["size_bytes"] for part in writer.parts),
        "total_uncompressed_bytes": total,
        "archive_parts": writer.parts,
        "symlinks": symlinks,
        "structure": structure,
    }
    path = os.path.join(args.out_dir, args.manifest)
    with open(path, "w") as handle:
        json.dump(manifest, handle, indent=2)
    print(f"  {len(structure)} members, {len(writer.parts)} parts -> {path}", file=sys.stderr)


if __name__ == "__main__":
    main()
