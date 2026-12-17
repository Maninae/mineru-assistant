"""Collector: SSH keys that grant access, SSH client config, key file modes, remote-access listeners.

Python 3.9 compatible (see config.py).

- authorized_keys: one item per key, identity = SHA256 fingerprint (computed here
  from the base64 blob, same format as `ssh-keygen -lf`); a new key is `high`.
- ~/.ssh/config: sha256.
- Private keys (files with a matching `.pub`, or named id_* / *.pem / *.key): mode
  only, never contents; group/world readable is a rule violation.
- Remote access: whether anything listens on the SSH, screen sharing, file
  sharing, remote Apple events, or printer sharing ports on a non-loopback address.
"""

import base64
import binascii
import hashlib
import os
from pathlib import Path
from typing import List, Optional, Tuple

from security_scan.bounded_io import display_path, file_mode_octal, read_text_in_process, sha256_of_file
from security_scan.config import GROUP_OR_WORLD_READ_BITS, REMOTE_ACCESS_PORTS
from security_scan.machine_context import MachineContext
from security_scan.model import CollectorResult, make_item, make_violation
from security_scan.socket_table import BindScope, classify_bind_scope

KEY_TYPE_PREFIXES = ("ssh-", "ecdsa-", "sk-ssh-", "sk-ecdsa-")
PRIVATE_KEY_NAME_SUFFIXES = (".pem", ".key")
PRIVATE_KEY_NAME_PREFIX = "id_"
NOT_PRIVATE_KEY_SUFFIXES = (".pub", ".old", ".bak")
NOT_PRIVATE_KEY_NAMES = frozenset({"config", "known_hosts", "known_hosts.old", "authorized_keys", "environment"})


def parse_authorized_key_line(line: str) -> Optional[Tuple[str, str, str]]:
    """(key_type, fingerprint, comment) for one authorized_keys line, or None.

    - Leading options (`command="..."`, `from=...`) are skipped by finding the key-type token.
    - The fingerprint is "SHA256:" + unpadded base64 of sha256(blob), like ssh-keygen.
    """
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return None
    tokens = stripped.split()
    for index, token in enumerate(tokens[:-1]):
        if token.startswith(KEY_TYPE_PREFIXES):
            try:
                blob = base64.b64decode(tokens[index + 1], validate=True)
            except (binascii.Error, ValueError):
                return None
            fingerprint = "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode("ascii").rstrip("=")
            comment = " ".join(tokens[index + 2:])
            return token, fingerprint, comment
    return None


def looks_like_private_key(path: Path, sibling_names: List[str]) -> bool:
    """Name-based guess (contents are never read): has a .pub sibling, or id_* / *.pem / *.key."""
    name = path.name
    if name in NOT_PRIVATE_KEY_NAMES or name.endswith(NOT_PRIVATE_KEY_SUFFIXES):
        return False
    if name + ".pub" in sibling_names:
        return True
    return name.startswith(PRIVATE_KEY_NAME_PREFIX) or name.endswith(PRIVATE_KEY_NAME_SUFFIXES)


def collect_ssh_directory(context: MachineContext, result: CollectorResult) -> None:
    """authorized_keys entries, config hash, private key modes."""
    ssh_directory = context.home / ".ssh"
    if not ssh_directory.is_dir():
        return
    authorized_keys = ssh_directory / "authorized_keys"
    if authorized_keys.is_file():
        for line in read_text_in_process(authorized_keys).splitlines():
            parsed = parse_authorized_key_line(line)
            if parsed is None:
                continue
            key_type, fingerprint, comment = parsed
            result.items.append(make_item(
                "authorized-key|%s" % fingerprint, "authorized_keys",
                facts={"key_type": key_type, "comment": comment[:120]}, alert_high=True))
    config_path = ssh_directory / "config"
    if config_path.is_file():
        result.items.append(make_item("ssh-config", "ssh-config", facts={"sha256": sha256_of_file(config_path)}))
    sibling_names = sorted(os.listdir(str(ssh_directory)))
    for name in sibling_names:
        key_path = ssh_directory / name
        if not key_path.is_file() or not looks_like_private_key(key_path, sibling_names):
            continue
        mode = file_mode_octal(key_path)
        result.items.append(make_item("private-key|%s" % name, "private-keys", facts={"mode": mode}))
        if int(mode, 8) & GROUP_OR_WORLD_READ_BITS:
            result.violations.append(make_violation(
                "private_key_readable_by_others", display_path(key_path),
                "SSH private key %s is readable by other users (mode %s)" % (display_path(key_path), mode),
                {"mode": mode}))


def collect_remote_access_listeners(context: MachineContext, result: CollectorResult) -> None:
    """One item per remote-access service: is its port open on a non-loopback address."""
    if context.sockets is None:
        result.failed_sources.append("remote-access")
        result.errors.append("socket table unavailable; remote-access ports not checked")
        return
    open_ports = set()
    for row in context.sockets:
        if row.is_listening and row.protocol.startswith("tcp") and classify_bind_scope(row.local_host) != BindScope.LOOPBACK:
            open_ports.add(row.local_port)
    for service, port in sorted(REMOTE_ACCESS_PORTS.items()):
        listening = str(port) in open_ports
        result.items.append(make_item(
            "remote-access|%s" % service, "remote-access", facts={"listening": listening, "port": port},
            alert_high=listening))


def collect(context: MachineContext) -> CollectorResult:
    """SSH files plus remote-access listeners."""
    result = CollectorResult()
    try:
        collect_ssh_directory(context, result)
    except OSError as ssh_error:
        result.errors.append("~/.ssh: %s" % ssh_error)
        result.failed_sources.extend(["authorized_keys", "ssh-config", "private-keys"])
    collect_remote_access_listeners(context, result)
    return result
