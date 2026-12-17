"""What every collector shares: one process table, one socket table, one project walk.

Python 3.9 compatible (see config.py).

The context is built once per scan (each part under its own deadline by the
runner) and then handed read-only to the collectors, which run one at a time.
`results` grows as collectors finish, so later collectors (public exposure,
indicators) can read earlier ones' items without re-running commands.
"""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from security_scan.bounded_io import display_path
from security_scan.model import CollectorResult
from security_scan.process_inventory import CodeSignatureCache, ProcessRecord, normalize_executable_for_identity
from security_scan.project_tree import ProjectTree
from security_scan.socket_table import SocketRow


@dataclass
class MachineContext:
    """Shared, already-collected machine state for one scan.

    - processes / sockets / project_tree are None when their probe failed; the
      collectors that need them then report themselves incomplete.
    - results: collector name -> CollectorResult, filled in run order.
    """

    home: Path
    mineru_home: Path
    project_roots: List[Path]
    today: str
    processes: Optional[Dict[int, ProcessRecord]] = None
    sockets: Optional[List[SocketRow]] = None
    project_tree: Optional[ProjectTree] = None
    signatures: CodeSignatureCache = field(default_factory=CodeSignatureCache)
    results: Dict[str, CollectorResult] = field(default_factory=dict)
    setup_errors: Dict[str, str] = field(default_factory=dict)
    budget: Optional[Any] = None  # collector_runner.ScanBudget for this scan (set by the pipeline)

    def executable_of(self, pid: Optional[int], fallback_name: str) -> str:
        """Executable path for a pid, or "name:<fallback>" when ps no longer has it."""
        if pid is not None and self.processes and pid in self.processes:
            return self.processes[pid].executable
        return "name:%s" % (fallback_name or "?")

    def identity_executable_of(self, pid: Optional[int], fallback_name: str) -> str:
        """Executable as used in item identity: version segments collapsed, home shown as `~`."""
        return display_path(Path(normalize_executable_for_identity(self.executable_of(pid, fallback_name))))

    def items_of(self, collector_name: str) -> List[dict]:
        """Items an earlier collector produced today ([] if it failed or has not run)."""
        result = self.results.get(collector_name)
        return list(result.items) if result is not None else []
