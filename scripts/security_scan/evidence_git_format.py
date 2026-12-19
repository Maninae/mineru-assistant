"""Git's on-disk formats, parsed without running git: commits, trees, pack deltas, pack indexes.

Python 3.9 compatible (see config.py). Pure parsing plus one bounded, symlink-refusing file reader;
evidence_git_objects.GitRepository puts these together. Names and e-mail addresses in commits are
never kept, only times, parents, tree ids, and the subject line.
"""

import hashlib
import os
import re
import stat
import struct
from bisect import bisect_left
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Tuple

from security_scan.removable_volumes import is_on_removable_volume, resolved_real_path

SHA1_HEX = re.compile(r"[0-9a-f]{40}")
SAFE_REF_NAME = re.compile(r"refs/[A-Za-z0-9._/-]{1,200}")
ZERO_SHA = "0" * 40
MAX_OBJECT_BYTES = 16 * 1024 * 1024
MAX_LOOSE_COMPRESSED_BYTES = 32 * 1024 * 1024
MAX_INDEX_BYTES = 128 * 1024 * 1024
MAX_SMALL_FILE_BYTES = 64 * 1024
MAX_PACKED_REFS_BYTES = 8 * 1024 * 1024
MAX_REFLOG_TAIL_BYTES = 2 * 1024 * 1024
MAX_DELTA_CHAIN = 64
MAX_SYMREF_HOPS = 5
MAX_PACKS = 64
OBJECT_CACHE_BYTES = 64 * 1024 * 1024
PACK_READ_CHUNK_BYTES = 64 * 1024
PACK_TYPE_NAMES = {1: "commit", 2: "tree", 3: "blob", 4: "tag"}
OFS_DELTA = 6
REF_DELTA = 7
IDX_V2_MAGIC = b"\xfftOc"
COMMITTER_TIME = re.compile(rb" (\d{1,12}) [+-]\d{4}$")


class GitReadError(Exception):
    """The repository could not be read as expected (missing object, unsupported format, bound hit)."""


@dataclass
class Commit:
    """What the evidence step keeps from a commit: no names, no e-mail addresses, no body."""

    sha: str
    tree: str
    parents: List[str]
    committer_time: int
    subject: str


@dataclass
class ReflogEntry:
    """One line of a reflog: the ref moved from `old` to `new` at `time` (epoch seconds)."""

    old: str
    new: str
    time: int
    message: str


@dataclass
class TreeEntry:
    """One entry of a tree object."""

    mode: str
    name: str
    sha: str


KIND_VOLUME = "removable-volume"
KIND_MISSING = "missing"


def local_kind(path: Path) -> str:
    """"dir", "file", "link", "other", "missing", or "removable-volume", from lstat only.

    Every path the evidence step classifies goes through here: Path.is_dir/is_file/exists follow
    symlinks, and a link onto a removable volume must never be stat'ed (a background job touching
    one can raise a consent dialog nobody answers).
    """
    if is_on_removable_volume(path):
        return KIND_VOLUME
    try:
        mode = os.lstat(str(path)).st_mode
    except OSError:
        return KIND_MISSING
    if stat.S_ISLNK(mode):
        return "link"
    if stat.S_ISDIR(mode):
        return "dir"
    return "file" if stat.S_ISREG(mode) else "other"


def resolved_local_path(path: Path) -> Optional[Path]:
    """The fully resolved path, or None when it is (or may be) on a removable volume; never touches a volume."""
    resolved = resolved_real_path(path)
    return Path(resolved) if resolved is not None else None


def read_regular_file(path: Path, max_bytes: int, offset: int = 0, length: Optional[int] = None) -> bytes:
    """Bytes of a regular, non-symlink file not on a removable volume (whole file capped, or a slice)."""
    if is_on_removable_volume(path):
        raise GitReadError("refusing a path on a removable volume")
    descriptor = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        status = os.fstat(descriptor)
        if not stat.S_ISREG(status.st_mode):
            raise GitReadError("not a regular file: %s" % path.name)
        if length is None:
            if status.st_size > max_bytes:
                raise GitReadError("file over the size bound: %s" % path.name)
            length = status.st_size
        os.lseek(descriptor, offset, os.SEEK_SET)
        chunks = []  # type: List[bytes]
        remaining = min(length, max_bytes)
        while remaining > 0:
            chunk = os.read(descriptor, min(remaining, PACK_READ_CHUNK_BYTES * 16))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)
    finally:
        os.close(descriptor)


def parse_commit(sha: str, data: bytes) -> Commit:
    """Commit fields the evidence step needs (tree, parents, committer time, subject)."""
    header, _, message = data.partition(b"\n\n")
    tree = ""
    parents = []  # type: List[str]
    committer_time = 0
    for line in header.split(b"\n"):
        if line.startswith(b"tree "):
            tree = line[5:].decode("ascii", "replace")
        elif line.startswith(b"parent "):
            parents.append(line[7:].decode("ascii", "replace"))
        elif line.startswith(b"committer "):
            match = COMMITTER_TIME.search(line)
            committer_time = int(match.group(1)) if match else 0
    if not SHA1_HEX.fullmatch(tree):
        raise GitReadError("malformed commit object")
    subject = message.split(b"\n", 1)[0].decode("utf-8", "replace")
    return Commit(sha=sha, tree=tree, parents=[parent for parent in parents if SHA1_HEX.fullmatch(parent)],
                  committer_time=committer_time, subject=subject)


def parse_tree(data: bytes) -> List[TreeEntry]:
    """Entries of a tree object (`<mode> <name>\\0<20-byte sha>` repeated)."""
    entries = []  # type: List[TreeEntry]
    position = 0
    while position < len(data):
        space = data.index(b" ", position)
        nul = data.index(b"\0", space)
        if nul + 21 > len(data):
            raise GitReadError("malformed tree object")
        entries.append(TreeEntry(mode=data[position:space].decode("ascii", "replace"),
                                 name=data[space + 1:nul].decode("utf-8", "surrogateescape"),
                                 sha=data[nul + 1:nul + 21].hex()))
        position = nul + 21
    return entries


def apply_delta(base: bytes, delta: bytes) -> bytes:
    """Git's pack delta format: source size, target size, then copy/insert instructions."""
    def varint(position: int) -> Tuple[int, int]:
        value, shift = 0, 0
        while True:
            byte = delta[position]
            position += 1
            value |= (byte & 0x7F) << shift
            shift += 7
            if not byte & 0x80:
                return value, position

    source_size, position = varint(0)
    target_size, position = varint(position)
    if source_size != len(base) or target_size > MAX_OBJECT_BYTES:
        raise GitReadError("delta does not fit its base or is over the size bound")
    output = bytearray()
    while position < len(delta):
        opcode = delta[position]
        position += 1
        if opcode & 0x80:
            copy_offset, copy_size = 0, 0
            for bit in range(4):
                if opcode & (1 << bit):
                    copy_offset |= delta[position] << (8 * bit)
                    position += 1
            for bit in range(3):
                if opcode & (1 << (4 + bit)):
                    copy_size |= delta[position] << (8 * bit)
                    position += 1
            copy_size = copy_size or 0x10000
            if copy_offset + copy_size > len(base):
                raise GitReadError("delta copies outside its base")
            output += base[copy_offset:copy_offset + copy_size]
        elif opcode:
            output += delta[position:position + opcode]
            position += opcode
        else:
            raise GitReadError("delta has a reserved opcode")
    if len(output) != target_size:
        raise GitReadError("delta produced the wrong size")
    return bytes(output)


@dataclass
class PackIndex:
    """A v2 pack index loaded into memory: sorted object names and their pack offsets."""

    pack_path: Path
    names: bytes
    count: int
    offsets: bytes
    large_offsets: bytes
    fanout: Tuple[int, ...] = field(default_factory=tuple)

    def offset_of(self, sha_bytes: bytes) -> Optional[int]:
        """Pack offset of an object, or None when this pack does not hold it."""
        first = sha_bytes[0]
        low = self.fanout[first - 1] if first else 0
        high = self.fanout[first]
        names = SortedPackNames(self.names)
        index = bisect_left(names, sha_bytes, low, high)
        if index >= high or names[index] != sha_bytes:
            return None
        offset = struct.unpack(">I", self.offsets[4 * index:4 * index + 4])[0]
        if offset & 0x80000000:
            large_index = offset & 0x7FFFFFFF
            offset = struct.unpack(">Q", self.large_offsets[8 * large_index:8 * large_index + 8])[0]
        return offset


class SortedPackNames:
    """Sequence view over the 20-byte names in an index, for bisect."""

    def __init__(self, names: bytes) -> None:
        self.names = names

    def __len__(self) -> int:
        return len(self.names) // 20

    def __getitem__(self, index: int) -> bytes:
        return self.names[20 * index:20 * index + 20]


def load_pack_index(index_path: Path) -> PackIndex:
    """Parse a v2 `.idx` file (v1 indexes are not supported and raise)."""
    data = read_regular_file(index_path, MAX_INDEX_BYTES)
    if data[:4] != IDX_V2_MAGIC or struct.unpack(">I", data[4:8])[0] != 2:
        raise GitReadError("unsupported pack index version")
    fanout = struct.unpack(">256I", data[8:8 + 1024])
    count = fanout[255]
    names_start = 8 + 1024
    offsets_start = names_start + 20 * count + 4 * count
    large_start = offsets_start + 4 * count
    return PackIndex(pack_path=index_path.with_suffix(".pack"), names=data[names_start:names_start + 20 * count],
                     count=count, offsets=data[offsets_start:large_start], large_offsets=data[large_start:-40],
                     fanout=fanout)




def git_blob_id(content: bytes) -> str:
    """The object id git would give these bytes as a blob."""
    return hashlib.sha1(b"blob %d\0" % len(content) + content).hexdigest()
