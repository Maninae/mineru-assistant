"""Read-only access to a git repository's own files (refs, reflog, loose and packed objects), without running git.

Python 3.9 compatible (see config.py). Used only by the intent-evidence step.

The scan never runs `git`: a repository's own config can make git execute programs (fsmonitor,
gpg.program, pagers). This module reads the object store directly instead:
  - refs: `HEAD`, loose `refs/...` files, `packed-refs`; symbolic refs followed at most a few hops;
  - reflog: `logs/HEAD` (only its tail is read);
  - objects: loose (zlib) and pack v2 (`.idx` + `.pack`, OFS/REF deltas), each checked against its SHA-1.
Bounds, so a hostile or huge repository cannot stall the step: object size, delta-chain depth,
index size, reflog tail, a decoded-object cache cap. Every file is opened with O_NOFOLLOW, must be
a regular file, and is never on a removable volume. Names and e-mail addresses in commits are
never kept, only times, parents, tree ids, and the subject line.
"""

import hashlib
import os
import re
import struct
import zlib
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from security_scan.evidence_git_format import (  # noqa: F401 (re-exported for callers)
    MAX_DELTA_CHAIN,
    MAX_INDEX_BYTES,
    MAX_LOOSE_COMPRESSED_BYTES,
    MAX_OBJECT_BYTES,
    MAX_PACKED_REFS_BYTES,
    MAX_PACKS,
    MAX_REFLOG_TAIL_BYTES,
    MAX_SMALL_FILE_BYTES,
    MAX_SYMREF_HOPS,
    OBJECT_CACHE_BYTES,
    OFS_DELTA,
    PACK_READ_CHUNK_BYTES,
    PACK_TYPE_NAMES,
    REF_DELTA,
    SAFE_REF_NAME,
    SHA1_HEX,
    ZERO_SHA,
    Commit,
    GitReadError,
    PackIndex,
    ReflogEntry,
    TreeEntry,
    apply_delta,
    git_blob_id,
    load_pack_index,
    local_kind,
    parse_commit,
    parse_tree,
    read_regular_file,
    resolved_local_path,
)
from security_scan.local_walk import walk_without_following


class GitRepository:
    """One repository (main checkout or linked worktree), read without running git."""

    def __init__(self, work_tree: Path, git_dir: Path, common_dir: Path) -> None:
        self.work_tree = work_tree
        self.git_dir = git_dir
        self.common_dir = common_dir
        self.packs = None  # type: Optional[List[PackIndex]]
        self.cache = {}  # type: Dict[str, Tuple[str, bytes]]
        self.cache_bytes = 0
        self.commits = {}  # type: Dict[str, Commit]
        self.trees = {}  # type: Dict[str, List[TreeEntry]]

    @classmethod
    def at(cls, work_tree: Path) -> "GitRepository":
        """The repository whose `.git` (folder, or `gitdir:` file of a linked worktree) is in `work_tree`."""
        dot_git = work_tree / ".git"
        kind = local_kind(dot_git)
        if kind == "dir":
            git_dir = dot_git  # type: Optional[Path]
        elif kind == "file":
            text = read_regular_file(dot_git, MAX_SMALL_FILE_BYTES).decode("utf-8", "replace").strip()
            if not text.startswith("gitdir: "):
                raise GitReadError(".git file without a gitdir line")
            git_dir = resolved_local_path(work_tree / text[len("gitdir: "):].strip())
        else:
            raise GitReadError(".git is a symlink, missing, or on a removable volume")
        if git_dir is None:
            raise GitReadError("gitdir resolves onto a removable volume")
        common_dir = git_dir  # type: Optional[Path]
        commondir_file = git_dir / "commondir"
        if local_kind(commondir_file) == "file":
            relative = read_regular_file(commondir_file, MAX_SMALL_FILE_BYTES).decode("utf-8", "replace").strip()
            common_dir = resolved_local_path(git_dir / relative)
        if common_dir is None or local_kind(git_dir) != "dir" or local_kind(common_dir) != "dir":
            raise GitReadError("git folder missing or on a removable volume")
        return cls(work_tree, git_dir, common_dir)

    # --- refs and reflog ---

    def resolve_ref(self, name: str, hops: int = 0) -> Optional[str]:
        """Commit id a ref (or HEAD) points at, following symbolic refs; None when it does not exist."""
        if hops > MAX_SYMREF_HOPS:
            raise GitReadError("symbolic ref loop")
        if name != "HEAD" and not (SAFE_REF_NAME.fullmatch(name) and ".." not in name):
            raise GitReadError("unexpected ref name")
        candidates = [self.git_dir / name] if name == "HEAD" else [self.common_dir / name]
        for path in candidates:
            if local_kind(path) == "file":
                text = read_regular_file(path, MAX_SMALL_FILE_BYTES).decode("utf-8", "replace").strip()
                if text.startswith("ref: "):
                    return self.resolve_ref(text[5:].strip(), hops + 1)
                return text if SHA1_HEX.fullmatch(text) else None
        return self.packed_refs().get(name)

    def packed_refs(self) -> Dict[str, str]:
        """`packed-refs` as {ref name: commit id} (peeled `^` lines skipped)."""
        path = self.common_dir / "packed-refs"
        if local_kind(path) != "file":
            return {}
        refs = {}  # type: Dict[str, str]
        for line in read_regular_file(path, MAX_PACKED_REFS_BYTES).decode("utf-8", "replace").splitlines():
            parts = line.split(" ", 1)
            if len(parts) == 2 and SHA1_HEX.fullmatch(parts[0]):
                refs[parts[1].strip()] = parts[0]
        return refs

    def remote_tracking_tips(self, max_refs: int = 200) -> List[str]:
        """Commit ids of `refs/remotes/*` (loose and packed), at most max_refs."""
        tips = [sha for name, sha in self.packed_refs().items() if name.startswith("refs/remotes/")]
        remotes = self.common_dir / "refs" / "remotes"
        if local_kind(remotes) == "dir":
            for directory, _subdirectories, file_names, _links in walk_without_following(remotes):
                for file_name in file_names:
                    if len(tips) >= max_refs:
                        return tips
                    relative = os.path.relpath(str(directory / file_name), str(self.common_dir)).replace(os.sep, "/")
                    try:
                        resolved = self.resolve_ref(relative)
                    except GitReadError:
                        continue
                    if resolved:
                        tips.append(resolved)
        return tips[:max_refs]

    def reflog(self) -> List[ReflogEntry]:
        """HEAD's reflog (oldest first), from at most the last MAX_REFLOG_TAIL_BYTES of the file."""
        path = self.git_dir / "logs" / "HEAD"
        if local_kind(path) != "file":
            return []
        size = os.lstat(str(path)).st_size
        start = max(0, size - MAX_REFLOG_TAIL_BYTES)
        data = read_regular_file(path, MAX_REFLOG_TAIL_BYTES, offset=start, length=size - start)
        lines = data.decode("utf-8", "replace").split("\n")
        if start:
            lines = lines[1:]
        entries = []  # type: List[ReflogEntry]
        for line in lines:
            identity, _, message = line.partition("\t")
            parts = identity.split(" ")
            match = re.search(r" (\d{1,12}) [+-]\d{4}$", identity)
            if len(parts) < 3 or not match or not SHA1_HEX.fullmatch(parts[0]) or not SHA1_HEX.fullmatch(parts[1]):
                continue
            entries.append(ReflogEntry(old=parts[0], new=parts[1], time=int(match.group(1)), message=message))
        return entries

    # --- objects ---

    def pack_indexes(self) -> List[PackIndex]:
        """Every readable v2 pack index (unreadable or v1 indexes are skipped)."""
        if self.packs is None:
            self.packs = []
            pack_dir = self.common_dir / "objects" / "pack"
            if local_kind(pack_dir) == "dir":
                for index_path in sorted(pack_dir.glob("*.idx"))[:MAX_PACKS]:
                    try:
                        self.packs.append(load_pack_index(index_path))
                    except (GitReadError, OSError, struct.error):
                        continue
        return self.packs

    def read_object(self, sha: str, depth: int = 0) -> Tuple[str, bytes]:
        """(type, content) of an object, verified against its SHA-1.

        `depth` counts delta bases already being resolved (OFS and REF deltas alike), so a long or
        cyclic chain stops at MAX_DELTA_CHAIN. Any decoding failure surfaces as GitReadError.
        """
        if not SHA1_HEX.fullmatch(sha):
            raise GitReadError("not an object id")
        if sha in self.cache:
            return self.cache[sha]
        try:
            found = self.read_loose(sha)
            if found is None:
                sha_bytes = bytes.fromhex(sha)
                for index in self.pack_indexes():
                    offset = index.offset_of(sha_bytes)
                    if offset is not None:
                        found = self.read_packed(index.pack_path, offset, depth)
                        break
        except (zlib.error, struct.error, IndexError, ValueError, OverflowError, RecursionError) as decode_error:
            raise GitReadError("undecodable object: %s" % type(decode_error).__name__)
        if found is None:
            raise GitReadError("object not found")
        kind, content = found
        if hashlib.sha1(b"%s %d\0" % (kind.encode("ascii"), len(content)) + content).hexdigest() != sha:
            raise GitReadError("object does not match its id")
        if self.cache_bytes + len(content) > OBJECT_CACHE_BYTES:
            self.cache.clear()
            self.cache_bytes = 0
        self.cache[sha] = found
        self.cache_bytes += len(content)
        return found

    def read_loose(self, sha: str) -> Optional[Tuple[str, bytes]]:
        """A loose object, or None when it is not stored loose."""
        path = self.common_dir / "objects" / sha[:2] / sha[2:]
        if local_kind(path) != "file":
            return None
        compressed = read_regular_file(path, MAX_LOOSE_COMPRESSED_BYTES)
        inflater = zlib.decompressobj()
        raw = inflater.decompress(compressed, MAX_OBJECT_BYTES + 64)
        header, _, content = raw.partition(b"\0")
        kind, _, size_text = header.decode("ascii", "replace").partition(" ")
        if kind not in PACK_TYPE_NAMES.values() or not size_text.isdigit() or int(size_text) != len(content):
            raise GitReadError("malformed or oversized loose object")
        return kind, content

    def read_packed(self, pack_path: Path, offset: int, depth: int) -> Tuple[str, bytes]:
        """The object at `offset` in a pack, deltas applied (chain depth bounded)."""
        if depth > MAX_DELTA_CHAIN:
            raise GitReadError("delta chain too deep")
        head = read_regular_file(pack_path, 64, offset=offset, length=64)
        if not head:
            raise GitReadError("pack offset out of range")
        byte = head[0]
        kind_number = (byte >> 4) & 7
        size = byte & 0x0F
        position, shift = 1, 4
        while byte & 0x80:
            byte = head[position]
            position += 1
            size |= (byte & 0x7F) << shift
            shift += 7
        if size > MAX_OBJECT_BYTES:
            raise GitReadError("packed object over the size bound")
        base = None  # type: Optional[Tuple[str, bytes]]
        if kind_number == OFS_DELTA:
            byte = head[position]
            position += 1
            distance = byte & 0x7F
            while byte & 0x80:
                byte = head[position]
                position += 1
                distance = ((distance + 1) << 7) | (byte & 0x7F)
            base = self.read_packed(pack_path, offset - distance, depth + 1)
        elif kind_number == REF_DELTA:
            base = self.read_object(head[position:position + 20].hex(), depth + 1)
            position += 20
        elif kind_number not in PACK_TYPE_NAMES:
            raise GitReadError("unknown packed object type")
        data = self.inflate_at(pack_path, offset + position, size)
        if base is None:
            return PACK_TYPE_NAMES[kind_number], data
        return base[0], apply_delta(base[1], data)

    def inflate_at(self, pack_path: Path, offset: int, size: int) -> bytes:
        """Inflate one zlib stream starting at `offset`, expecting exactly `size` bytes."""
        inflater = zlib.decompressobj()
        output = bytearray()
        position = offset
        while not inflater.eof:
            chunk = read_regular_file(pack_path, PACK_READ_CHUNK_BYTES, offset=position, length=PACK_READ_CHUNK_BYTES)
            if not chunk:
                raise GitReadError("pack ended inside an object")
            position += len(chunk)
            output += inflater.decompress(chunk, size + 1 - len(output))
            if len(output) > size:
                raise GitReadError("packed object larger than its header says")
        if len(output) != size:
            raise GitReadError("packed object size mismatch")
        return bytes(output)

    # --- parsed views ---

    def commit(self, sha: str) -> Commit:
        """A parsed commit (cached)."""
        if sha not in self.commits:
            kind, data = self.read_object(sha)
            if kind != "commit":
                raise GitReadError("expected a commit")
            self.commits[sha] = parse_commit(sha, data)
        return self.commits[sha]

    def tree(self, sha: str) -> List[TreeEntry]:
        """A parsed tree (cached)."""
        if sha not in self.trees:
            kind, data = self.read_object(sha)
            if kind != "tree":
                raise GitReadError("expected a tree")
            self.trees[sha] = parse_tree(data)
        return self.trees[sha]

    def entry_at(self, tree_sha: str, relative_path: str) -> Optional[TreeEntry]:
        """The tree entry at a slash-separated path below a tree, or None when absent."""
        current = None  # type: Optional[TreeEntry]
        sha = tree_sha
        for part in [part for part in relative_path.split("/") if part]:
            if current is not None and current.mode != "40000":
                return None
            current = next((entry for entry in self.tree(sha) if entry.name == part), None)
            if current is None:
                return None
            sha = current.sha
        return current

    def blob(self, sha: str) -> bytes:
        """Content of a blob."""
        kind, data = self.read_object(sha)
        if kind != "blob":
            raise GitReadError("expected a blob")
        return data
