#!/usr/bin/env python3
"""Seed a synthetic torrent, pack it from its magnet, and check the result byte for byte.

This is the regression test for tools/magnet_to_tar_parts.py: it covers a nested
tree, pad files, a file that spans pieces, an empty file, part boundaries inside a
member, and the hole punching that keeps the downloader's own disk small.

    python3 tools/magnet_packer_selftest.py
"""

import hashlib
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time

import libtorrent as lt

BLOCK = 512
HERE = os.path.dirname(os.path.abspath(__file__))
PACKER = os.path.join(HERE, "magnet_to_tar_parts.py")
SEED_PORT = 51413

LAYOUT = {
    "bin/game.exe": 3_000_000,
    "bin/lib/libcore.so": 5_500_000,
    "data/pack0.bin": 4_000_000,
    "data/pack1.bin": 2_200_000,
    "data/empty.bin": 0,
    "readme.txt": 12_000,
}


def fail(message):
    print(f"self-test failed: {message}", file=sys.stderr)
    raise SystemExit(1)


def write_payload(root):
    payload = os.path.join(root, "payload", "Game")
    generator = random.Random(7)
    for relative, size in LAYOUT.items():
        target = os.path.join(payload, relative)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "wb") as handle:
            handle.write(generator.randbytes(size))
    return payload


def make_torrent(payload, root):
    storage = lt.file_storage()
    lt.add_files(storage, payload)
    creator = lt.create_torrent(storage, piece_size=32768)
    lt.set_piece_hashes(creator, os.path.dirname(payload))
    body = lt.bencode(creator.generate())
    path = os.path.join(root, "game.torrent")
    with open(path, "wb") as handle:
        handle.write(body)
    return path, body


class Seeder:
    """A local swarm of one, so the packer reads real pieces over a real connection."""

    def __init__(self, save_path, torrent_body):
        self.session = lt.session({
            "listen_interfaces": f"127.0.0.1:{SEED_PORT}",
            "alert_mask": 0,
            "enable_dht": False,
            "enable_lsd": False,
            "enable_upnp": False,
            "enable_natpmp": False,
        })
        params = lt.add_torrent_params()
        params.ti = lt.torrent_info(torrent_body)
        params.save_path = save_path
        params.flags &= ~lt.torrent_flags.paused
        self.handle = self.session.add_torrent(params)

    def wait(self, timeout=120):
        deadline = time.time() + timeout
        while not self.handle.status().is_seeding:
            if time.time() > deadline:
                fail("the local seeder never finished checking its files")
            time.sleep(0.2)


def pack(magnet, out_dir, work_dir, *extra):
    command = [
        sys.executable, PACKER,
        "--magnet", magnet,
        "--title", "Self Test Game",
        "--out-dir", out_dir,
        "--part-mb", "1",
        "--work-dir", work_dir,
        "--peer", f"127.0.0.1:{SEED_PORT}",
        "--min-free-mb", "64",
        "--metadata-timeout", "180",
        "--stall-timeout", "180",
        *extra,
    ]
    result = subprocess.run(command)
    if result.returncode != 0:
        fail(f"the packer exited {result.returncode}")


def read_tar_offsets(path):
    """Path -> byte offset of each regular member, straight out of the tar stream."""
    found = {}
    offset = 0
    with open(path, "rb") as handle:
        while True:
            handle.seek(offset)
            block = handle.read(BLOCK)
            if len(block) < BLOCK or block == b"\x00" * BLOCK:
                break
            name = block[0:100].split(b"\x00")[0].decode("utf-8", "replace")
            size = int(block[124:136].split(b"\x00")[0].strip() or b"0", 8)
            kind = block[156:157]
            if kind in (b"0", b"\x00"):
                found[name] = (offset, size)
            offset += BLOCK + -(-size // BLOCK) * BLOCK
    return found


def digest(root):
    seen = {}
    for directory, _, names in os.walk(root):
        for name in names:
            path = os.path.join(directory, name)
            with open(path, "rb") as handle:
                seen[os.path.relpath(path, root)] = hashlib.sha256(handle.read()).hexdigest()
    return seen


def disk_used(path):
    total = 0
    for directory, _, names in os.walk(path):
        for name in names:
            stat = os.stat(os.path.join(directory, name))
            total += stat.st_blocks * 512
    return total


def check_full_pack(root, payload, work_dir):
    parts_dir = os.path.join(root, "parts")
    pack(lt.make_magnet_uri(lt.torrent_info(open(os.path.join(root, "game.torrent"), "rb").read())),
         parts_dir, work_dir)

    manifest = json.load(open(os.path.join(parts_dir, "game_installer.json")))
    if manifest["total_uncompressed_bytes"] != sum(LAYOUT.values()):
        fail("the manifest's byte count disagrees with the payload")
    if len(manifest["structure"]) != len(LAYOUT):
        fail(f"the manifest lists {len(manifest['structure'])} members, expected {len(LAYOUT)}")

    archive = os.path.join(root, "out.tar")
    with open(archive, "wb") as out:
        for part in manifest["archive_parts"]:
            with open(os.path.join(parts_dir, part["name"]), "rb") as handle:
                data = handle.read()
            if len(data) != part["size_bytes"]:
                fail(f"{part['name']} is {len(data)} bytes, the manifest says {part['size_bytes']}")
            out.write(data)
    if os.path.getsize(archive) != manifest["archive_bytes"]:
        fail("archive_bytes does not match the parts on disk")

    # offsets and part assignment: what a repair or a resume relies on
    members = read_tar_offsets(archive)
    bounds, running = [], 0
    for part in manifest["archive_parts"]:
        running += part["size_bytes"]
        bounds.append(running)
    for entry in manifest["structure"]:
        relative = entry["relative_path"]
        if relative not in members:
            fail(f"{relative} is in the manifest but not in the tar")
        offset, size = members[relative]
        if offset != entry["offset"]:
            fail(f"{relative} sits at {offset} in the tar, the manifest says {entry['offset']}")
        if size != entry["size_bytes"]:
            fail(f"{relative} is {size} bytes in the tar, the manifest says {entry['size_bytes']}")
        end = bounds[entry["part"]]
        start = bounds[entry["part"] - 1] if entry["part"] else 0
        if not start <= offset < end:
            fail(f"{relative} is said to be in part {entry['part']}, which covers {start}-{end}")

    extract = os.path.join(root, "extract")
    shutil.rmtree(extract, ignore_errors=True)
    os.makedirs(extract)
    subprocess.run(["tar", "-xf", archive, "-C", extract], check=True)
    # the torrent keeps its own top-level folder, so compare the trees below it
    top = manifest["structure"][0]["relative_path"].split("/")[0] + "/"
    wanted = digest(payload)
    got = {key[len(top):]: value for key, value in digest(extract).items()
           if key.startswith(top)}
    if wanted != got:
        missing = sorted(set(wanted) - set(got))
        differing = sorted(key for key in wanted if key in got and wanted[key] != got[key])
        fail(f"extracted tree differs: missing {missing}, differing {differing}")

    kept = disk_used(work_dir)
    if kept > sum(LAYOUT.values()) // 4:
        fail(f"the downloader still holds {kept} bytes of a {sum(LAYOUT.values())} byte torrent")

    print(f"  full pack: {len(manifest['archive_parts'])} parts, every member byte-identical, "
          f"{kept} bytes left of {sum(LAYOUT.values())}", file=sys.stderr)


def check_limit(root, work_dir):
    parts_dir = os.path.join(root, "limited")
    pack(lt.make_magnet_uri(lt.torrent_info(open(os.path.join(root, "game.torrent"), "rb").read())),
         parts_dir, work_dir + "-limited", "--limit", "2")
    manifest = json.load(open(os.path.join(parts_dir, "game_installer.json")))
    if len(manifest["structure"]) != 2:
        fail(f"--limit 2 produced {len(manifest['structure'])} members")
    print("  limit pack: stopped after 2 members", file=sys.stderr)


def main():
    root = tempfile.mkdtemp(prefix="magnet-selftest-")
    try:
        payload = write_payload(root)
        path, body = make_torrent(payload, root)
        print(f"  payload {sum(LAYOUT.values())} bytes, torrent {path}", file=sys.stderr)

        seeder = Seeder(os.path.dirname(payload), body)
        seeder.wait()

        check_full_pack(root, payload, os.path.join(root, "download"))
        check_limit(root, os.path.join(root, "download"))
        print("magnet packer self-test passed", file=sys.stderr)
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
