#!/usr/bin/env python3
"""Turn a magnet link into tar parts and a game_installer.json, without keeping the torrent.

A hosted runner has about 14 GB of disk, so a 139 GiB torrent cannot be downloaded,
let alone unpacked. This does not download it either: libtorrent is told to walk the
torrent in order, each file is written into a tar that is cut into parts and
uploaded as it goes, the bytes are read straight off the torrent's own files, and
the regions the tar already holds are punched back out of those files. The
downloader is paused whenever the free space on the runner gets tight, and resumed
as soon as the tar needs the next piece, so the whole torrent is never on disk.

Files are written in the order the torrent lays them out, which is the order the
downloader fetches them in, so nothing is fetched twice.

The manifest is written as the tar goes: each member's offset is known the moment
it is written, so `game_installer.json` needs no second pass.

    magnet_to_tar_parts.py --magnet 'magnet:?xt=urn:btih:...' \
        --title "Phantom Blade Zero" --out-dir /tmp/parts --part-mb 1900 \
        --upload-tag PBZ
"""

import argparse
import ctypes
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time

import libtorrent as lt

DEBUG = bool(os.environ.get("MAGNET_PACK_DEBUG"))
BLOCK = 512
PUNCH_BLOCK = 4096
RELEASE_CHUNK = 64 << 20
HARD_FLOOR = 256 << 20


SECRET = re.compile(r"(passkey=|key=|auth=)[^&\s)\]]+", re.IGNORECASE)


def redact(text):
    """Announce URLs carry a passkey, and alerts get printed."""
    return SECRET.sub(r"\1<redacted>", str(text))


def categories(*names):
    """The alert categories behind a piece read, under either binding's spelling."""
    mask = 0
    for name in names:
        found = getattr(lt.alert.category_t, name, None)
        if found is not None:
            mask |= int(found)
    return mask


def tar_header(name, size, mode=0o644, mtime=0, typeflag=b"0", linkname=""):
    header = bytearray(BLOCK)
    encoded = name.encode("utf-8")[:100]
    header[0 : len(encoded)] = encoded
    header[100:108] = f"{mode:07o}\x00".encode()
    header[108:116] = b"0000000\x00"
    header[116:124] = b"0000000\x00"
    header[124:136] = f"{size:011o}\x00".encode()
    header[136:148] = f"{mtime:011o}\x00".encode()
    header[148:156] = b" " * 8
    header[156:157] = typeflag
    link = linkname.encode("utf-8")[:100]
    header[157 : 157 + len(link)] = link
    header[257:263] = b"ustar\x00"
    header[263:265] = b"00"
    checksum = sum(header)
    header[148:156] = f"{checksum:06o}\x00 ".encode()
    return bytes(header)


class PartWriter:
    """Cuts the tar stream into parts and hands each finished part to the uploader."""

    def __init__(self, out_dir, part_bytes, upload_tag, repo, prefix, hold=None, resume=None):
        self.out_dir = out_dir
        self.part_bytes = part_bytes
        self.upload_tag = upload_tag
        self.repo = repo
        self.prefix = prefix
        self.hold = hold
        self.resume = resume
        self.index = 0
        self.handle = None
        self.written = 0
        self.parts = []
        self.total = 0
        os.makedirs(out_dir, exist_ok=True)
        self._open()

    def _open(self):
        path = os.path.join(self.out_dir, f"{self.prefix}{self.index:04d}")
        self.handle = open(path, "wb")
        self.path = path
        self.index += 1
        self.written = 0

    def absolute(self):
        return self.total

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
            self.total += take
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
            # the swarm has nothing to do while a part goes up, and staying paused
            # is what stops it from downloading the torrent faster than the tar fills
            if self.hold:
                self.hold()
            subprocess.run(
                ["gh", "release", "upload", self.upload_tag, self.path,
                 "--repo", self.repo, "--clobber"],
                check=True,
            )
            os.remove(self.path)
            if self.resume:
                self.resume()
        self._open()

    def finish(self):
        if self.written:
            self._close()
        self.handle.close()
        if os.path.exists(self.path):
            os.remove(self.path)


class Releaser:
    """Gives the torrent's disk space back as soon as the tar holds the bytes.

    libtorrent writes every piece it downloads into the torrent's files, so a
    139 GiB torrent would fill the runner. Punching a hole in a region the tar has
    already taken drops those blocks without moving the file.
    """

    FALLOC_FL_KEEP_SIZE = 0x01
    FALLOC_FL_PUNCH_HOLE = 0x02

    def __init__(self):
        self.libc = ctypes.CDLL("libc.so.6", use_errno=True)
        self.libc.fallocate.argtypes = [
            ctypes.c_int, ctypes.c_int, ctypes.c_int64, ctypes.c_int64,
        ]
        self.libc.fallocate.restype = ctypes.c_int
        self.disabled = False

    def punch(self, path, start, end):
        """Punch [start, end) out of path and return the offset to resume from."""
        if self.disabled:
            return start
        start = -(-start // PUNCH_BLOCK) * PUNCH_BLOCK
        end = end // PUNCH_BLOCK * PUNCH_BLOCK
        if end <= start:
            return start
        try:
            descriptor = os.open(path, os.O_WRONLY)
        except OSError:
            return start
        try:
            mode = self.FALLOC_FL_PUNCH_HOLE | self.FALLOC_FL_KEEP_SIZE
            if self.libc.fallocate(descriptor, mode, start, end - start) != 0:
                self.disabled = True
                error = ctypes.get_errno()
                print(
                    f"  cannot punch holes (errno {error}); the torrent's files stay "
                    "on disk for the rest of the pack",
                    file=sys.stderr,
                )
                return start
            return end
        finally:
            os.close(descriptor)


class TorrentSource:
    """One torrent behind a magnet link, fetched in order and read from disk."""

    def __init__(self, magnet, work_dir, stall_timeout, peers, port, min_free):
        settings = {
            "user_agent": "magnet-to-tar-parts/1.0",
            "alert_mask": categories(
                "error_notification", "error_notifications",
                "tracker_notification", "tracker_notifications",
            ),
            "alert_queue_size": 512,
            "connections_limit": 256,
            "listen_interfaces": f"0.0.0.0:{port},[::]:{port}",
        }
        self.session = lt.session(settings)
        self.stall_timeout = stall_timeout
        self.work_dir = work_dir
        self.min_free = min_free
        self.held = False

        params = lt.add_torrent_params()
        params.url = magnet
        params.save_path = work_dir
        params.storage_mode = lt.storage_mode_t.storage_mode_sparse
        params.flags &= ~lt.torrent_flags.paused
        # the tar has to be written in torrent order anyway, so let the downloader
        # walk the torrent in order too instead of picking pieces by rarity
        params.flags |= lt.torrent_flags.sequential_download
        if peers:
            params.peers = peers
        self.handle = self.session.add_torrent(params)

    def _alerts(self, wait_ms=0):
        if wait_ms:
            self.session.wait_for_alert(wait_ms)
        return list(self.session.pop_alerts())

    def _check_errors(self, alerts):
        for alert in alerts:
            if DEBUG:
                print(f"  {type(alert).__name__}: {redact(alert.message())}", file=sys.stderr)
            if isinstance(alert, (lt.torrent_error_alert, lt.file_error_alert)):
                raise SystemExit(f"torrent failed: {alert.message()}")

    def trackers(self):
        """What each tracker last said, for when the magnet finds nobody."""
        try:
            entries = self.handle.status().trackers
        except Exception:  # noqa: BLE001 - an older binding without the field
            return []
        lines = []
        for entry in entries:
            said = entry.message or ("no reply yet" if not entry.fails else f"{entry.fails} failures")
            lines.append(f"    {redact(entry.url)}: {redact(said)}")
        return lines

    def metadata(self, timeout):
        deadline = time.time() + timeout
        while True:
            current = self.handle.torrent_file()
            if current is not None:
                return current
            self._check_errors(self._alerts(1000))
            if time.time() > deadline:
                status = self.handle.status()
                tracked = "\n".join(self.trackers())
                raise SystemExit(
                    f"no metadata after {timeout}s: {status.num_peers} peers, "
                    f"{status.num_seeds} seeds - is anyone seeding this magnet?"
                    + (f"\n  trackers:\n{tracked}" if tracked else "")
                )

    def free(self):
        return shutil.disk_usage(self.work_dir).free

    def pause(self):
        if not self.held:
            self.handle.pause()
            self.held = True

    def resume(self):
        if self.held:
            self.handle.resume()
            self.held = False

    def _throttle(self):
        """Pause the swarm while the runner's disk is nearly full."""
        free = self.free()
        if free < HARD_FLOOR:
            raise SystemExit(
                f"only {free >> 20} MiB free with the tar still filling - the torrent "
                "does not fit on this runner"
            )
        if free < self.min_free:
            if DEBUG and not self.held:
                print(f"  {free >> 20} MiB free: pausing the swarm", file=sys.stderr)
            self.pause()

    def wait_for_piece(self, index):
        """Block until the piece is on disk and complete."""
        waiting_since = time.time()
        while not self.handle.have_piece(index):
            self._check_errors(self._alerts())
            if self.held:
                # the tar needs data that is not here yet, so let the swarm run
                self.resume()
            if time.time() - waiting_since > self.stall_timeout:
                status = self.handle.status()
                raise SystemExit(
                    f"piece {index} did not arrive in {int(self.stall_timeout)}s "
                    f"({status.num_peers} peers, {status.num_seeds} seeds, "
                    f"{status.download_rate} B/s) - the swarm stalled"
                )
            time.sleep(0.05)
        self._throttle()

    def hash_for(self, index):
        try:
            return bytes(self.handle.hash_for_piece(index))
        except Exception:  # noqa: BLE001 - a v2-only torrent has no v1 hash to compare
            return b""

    def status(self):
        return self.handle.status()


def relative_path(storage, index):
    """A path inside the tar: no leading slash, no way out of the install root."""
    raw = storage.file_path(index).replace("\\", "/")
    parts = [part for part in raw.split("/") if part not in ("", ".")]
    if raw.startswith("/") or any(part == ".." for part in parts):
        raise SystemExit(f"refusing torrent path that escapes the install root: {raw!r}")
    if not parts:
        raise SystemExit(f"refusing empty torrent path at file {index}")
    return "/".join(parts)


def tar_order(info):
    """Members in torrent layout order, the order the downloader fetches them in."""
    storage = info.files()
    members = []
    for index in range(storage.num_files()):
        flags = storage.file_flags(index)
        if flags & lt.file_storage.flag_pad_file:
            continue
        path = relative_path(storage, index)
        if flags & lt.file_storage.flag_symlink:
            members.append((storage.file_offset(index), "symlink", index, path, 0))
            continue
        size = storage.file_size(index)
        members.append((storage.file_offset(index), "file", index, path, size))
    members.sort(key=lambda member: member[0])
    return members


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--magnet", required=True)
    parser.add_argument("--title", required=True)
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--part-mb", type=int, default=1900)
    parser.add_argument("--prefix", default="game_data.tar.")
    parser.add_argument("--manifest", default="game_installer.json")
    parser.add_argument("--version", default="")
    parser.add_argument("--upload-tag", default="", help="release tag to upload parts to")
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--limit", type=int, default=0, help="stop after this many members")
    parser.add_argument(
        "--min-free-mb", type=int, default=2048,
        help="pause the swarm when the runner has less free space than this",
    )
    parser.add_argument(
        "--metadata-timeout", type=int, default=900,
        help="seconds to wait for the magnet's metadata",
    )
    parser.add_argument(
        "--stall-timeout", type=int, default=900,
        help="seconds one piece may take before the swarm is called dead",
    )
    parser.add_argument("--port", type=int, default=6881)
    parser.add_argument(
        "--peer", action="append", default=[],
        help="known peer as host:port, repeatable (for a swarm without trackers)",
    )
    parser.add_argument("--work-dir", default="", help="where libtorrent keeps its files")
    args = parser.parse_args()

    peers = []
    for peer in args.peer:
        host, _, port = peer.rpartition(":")
        if not host or not port.isdigit():
            raise SystemExit(f"--peer wants host:port, got {peer!r}")
        peers.append((host, int(port)))

    work_dir = args.work_dir or os.path.join(args.out_dir, ".torrent")
    os.makedirs(work_dir, exist_ok=True)

    source = TorrentSource(
        args.magnet, work_dir, args.stall_timeout, peers, args.port,
        args.min_free_mb * 1024 * 1024,
    )
    info = source.metadata(args.metadata_timeout)
    piece_length = info.piece_length()
    members = tar_order(info)
    total_bytes = sum(member[4] for member in members if member[1] == "file")
    print(
        f"  {info.name()}: {len(members)} members, {total_bytes} bytes, "
        f"{info.num_pieces()} pieces of {piece_length} bytes",
        file=sys.stderr,
    )
    if args.limit:
        members = members[: args.limit]

    releaser = Releaser()
    writer = PartWriter(
        args.out_dir, args.part_mb * 1024 * 1024, args.upload_tag, args.repo, args.prefix,
        hold=source.pause, resume=source.resume,
    )

    structure = []
    symlinks = []
    total = 0
    started = time.time()

    for number, (offset, kind, index, path, size) in enumerate(members):
        if kind == "symlink":
            target = info.files().symlink(index)
            writer.write(tar_header(path, 0, mode=0o777, typeflag=b"2", linkname=target))
            symlinks.append({"relative_path": path, "target": target})
            continue

        member_offset = writer.absolute()
        writer.write(tar_header(path, size, mode=0o755 if path.endswith(".exe") else 0o644))
        structure.append(
            {"relative_path": path, "size_bytes": size, "offset": member_offset, "part": 0}
        )
        total += size

        absolute = os.path.join(work_dir, path)
        released = 0
        if size:
            piece = offset // piece_length
            last = (offset + size - 1) // piece_length
            handle = None
            try:
                while piece <= last:
                    source.wait_for_piece(piece)
                    if handle is None:
                        handle = open(absolute, "rb")
                    begin = max(offset, piece * piece_length)
                    finish = min(offset + size, (piece + 1) * piece_length)
                    chunk = os.pread(handle.fileno(), finish - begin, begin - offset)
                    if len(chunk) != finish - begin:
                        raise SystemExit(
                            f"{path}: short read at {begin - offset} "
                            f"({len(chunk)} of {finish - begin} bytes)"
                        )
                    if begin == piece * piece_length and finish == (piece + 1) * piece_length:
                        expected = source.hash_for(piece)
                        if expected and hashlib.sha1(chunk).digest() != expected:
                            raise SystemExit(f"{path}: piece {piece} does not match its hash")
                    writer.write(chunk)
                    consumed = finish - offset
                    if consumed - released >= RELEASE_CHUNK or consumed == size:
                        released = releaser.punch(absolute, released, consumed)
                    piece += 1
            finally:
                if handle is not None:
                    handle.close()

        pad = (-size) % BLOCK
        if pad:
            writer.write(b"\x00" * pad)

        elapsed = time.time() - started
        if (number + 1) % 200 == 0:
            rate = total / elapsed if elapsed else 0
            print(
                f"  {number + 1}/{len(members)} members, {total} bytes, "
                f"{rate / 1e6:.1f} MB/s, {source.free() >> 20} MiB free",
                file=sys.stderr,
            )

    writer.write(b"\x00" * (BLOCK * 2))
    writer.finish()

    bounds = []
    written = 0
    for part in writer.parts:
        written += part["size_bytes"]
        bounds.append(written)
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
        "created_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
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
