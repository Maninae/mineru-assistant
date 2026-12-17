"""Collector: the set of git remote hosts/owners across the project roots.

Python 3.9 compatible (see config.py).

Identity = "host/owner" (e.g. "github.com/some-org"), so cloning another repo of a
known owner is quiet while a remote pointing somewhere new (a planted `backup`
remote to an unknown host, per the agent-targeted web-instruction campaign) is a finding.
`.git/config` files are parsed directly; no git process is started.
"""

import re
from typing import Dict, List, Optional, Tuple

from security_scan.bounded_io import display_path, read_text_in_process
from security_scan.machine_context import MachineContext
from security_scan.model import CollectorResult, make_item

REMOTE_SECTION = re.compile(r'^\s*\[remote\s+"([^"]+)"\]\s*$')
ANY_SECTION = re.compile(r"^\s*\[")
URL_LINE = re.compile(r"^\s*url\s*=\s*(\S+)\s*$")
SCP_LIKE_URL = re.compile(r"^(?:[^@/]+@)?([^:/]+):(?!//)(.+)$")
SCHEME_URL = re.compile(r"^[a-z+]+://(?:[^@/]+@)?([^/:]+)(?::\d+)?/(.+)$")
MAX_REPOS_LISTED = 5


def parse_git_config_remotes(text: str) -> List[Tuple[str, str]]:
    """(remote name, url) pairs from a `.git/config` text."""
    remotes = []  # type: List[Tuple[str, str]]
    current = None  # type: Optional[str]
    for line in text.splitlines():
        section = REMOTE_SECTION.match(line)
        if section:
            current = section.group(1)
            continue
        if ANY_SECTION.match(line):
            current = None
            continue
        url = URL_LINE.match(line)
        if current is not None and url:
            remotes.append((current, url.group(1)))
    return remotes


def host_and_owner(url: str) -> str:
    """"git@github.com:org/repo.git" / "https://github.com/org/repo" -> "github.com/org".

    Local paths and file:// remotes map to "local"; credentials in URLs are dropped.
    """
    if url.startswith(("/", ".", "file://")):
        return "local"
    for pattern in (SCHEME_URL, SCP_LIKE_URL):
        match = pattern.match(url)
        if match:
            owner = match.group(2).strip("/").split("/", 1)[0]
            return "%s/%s" % (match.group(1).lower(), owner)
    return "unparsed"


def collect(context: MachineContext) -> CollectorResult:
    """One item per distinct host/owner; which repos use it and remote names are info only."""
    if context.project_tree is None:
        return CollectorResult(complete=False, errors=["project walk unavailable"])
    repos_by_owner = {}  # type: Dict[str, List[str]]
    names_by_owner = {}  # type: Dict[str, set]
    result = CollectorResult()
    for config_path in context.project_tree.git_config_files:
        try:
            remotes = parse_git_config_remotes(read_text_in_process(config_path))
        except OSError as read_error:
            result.errors.append("cannot read %s: %s" % (display_path(config_path), read_error))
            result.complete = False
            continue
        repo = display_path(config_path.parent.parent)
        for remote_name, url in remotes:
            owner = host_and_owner(url)
            repos_by_owner.setdefault(owner, []).append(repo)
            names_by_owner.setdefault(owner, set()).add(remote_name)
    for owner, repos in sorted(repos_by_owner.items()):
        result.items.append(make_item(
            "remote-owner|%s" % owner, "git-config", facts={"host_owner": owner},
            info={"repo_count": len(set(repos)), "example_repos": sorted(set(repos))[:MAX_REPOS_LISTED],
                  "remote_names": sorted(names_by_owner[owner])}))
    return result
