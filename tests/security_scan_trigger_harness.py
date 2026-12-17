"""Shared harness for the security-scan trigger tests: a scratch workspace wired like an install,
a stub agent (CC_BIN) and a stub delivery command (DELIVER_BIN) that record what they were given."""

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Dict, Optional

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "scripts"
TRIGGER = SCRIPTS / "trigger-security-scan-claude-code.sh"
GUARDED_FILES = ("baseline.json", "indicators.json", "SECURITY-FAQ.md", "approvals.log")
INDICATOR = {"id": "known", "name": "Known", "added": "2026-01-01", "source_url": "https://example.invalid/a",
             "notes": "", "checks": [{"type": "path_exists", "path": "~/.known-bad"}]}
FAQ = "# FAQ\n\n## Threats to watch for\n\n### Old threat (added 2026-01-01)\n- trace\n\n## Proposed by the agent (unconfirmed)\n\n(hints)\n"


def make_workspace(tmp_path: Path, copy_package: bool = False) -> Path:
    """A workspace laid out like a real install: trust files, scripts (linked or copied), agent definitions,
    and instructions.

    As `mineru profile install` does, `security/` and `briefs_security/` are links into
    `profiles/example/`, and `scripts/*` and `.claude/agents/*` are links into the engine checkout.
    """
    workspace = tmp_path / "ws"
    profile = workspace / "profiles" / "example"
    (profile / "security").mkdir(parents=True)
    (profile / "briefs_security").mkdir()
    (workspace / "security").symlink_to(profile / "security")
    (workspace / "briefs_security").symlink_to(profile / "briefs_security")
    security = workspace / "security"
    (security / "baseline.json").write_text(json.dumps({"collectors": {"x": {}}, "integrity": {}}))
    (security / "approvals.log").write_text('{"event": "init"}\n')
    (security / "indicators.json").write_text(json.dumps({"indicators": [INDICATOR]}, indent=2))
    (security / "SECURITY-FAQ.md").write_text(FAQ)
    scripts = workspace / "scripts"
    scripts.mkdir()
    for package in ("security_scan", "health_watchdog"):
        if copy_package:
            shutil.copytree(str(SCRIPTS / package), str(scripts / package), ignore=shutil.ignore_patterns("__pycache__"))
        else:
            (scripts / package).symlink_to(SCRIPTS / package)
    (scripts / "security-scan-tool.sh").symlink_to(SCRIPTS / "security-scan-tool.sh")
    agents = workspace / ".claude" / "agents"
    agents.mkdir(parents=True)
    for definition in (REPO / "engine" / "claude-agents").glob("*.md"):
        (agents / definition.name).symlink_to(definition)
    (workspace / "recurring").mkdir()
    (workspace / "recurring" / "security-scan.md").write_text("# instructions\n")
    return workspace


def write_stub(path: Path, body: str) -> Path:
    """An executable bash stub."""
    path.write_text("#!/bin/bash\n" + body)
    path.chmod(0o755)
    return path


DEFAULT_RESEARCH_BODY = "echo '- Example campaign (2026-01-01): nothing on this machine type'"


def run_trigger(tmp_path: Path, workspace: Path, agent_body: str, extra_env: Optional[Dict[str, str]] = None,
                research_body: str = DEFAULT_RESEARCH_BODY,
                timeout: int = 180) -> subprocess.CompletedProcess:
    """Run the real trigger with a stub agent and a recording delivery stub."""
    record = tmp_path / "agent-record.txt"
    research_record = tmp_path / "research-record.txt"
    agent = write_stub(tmp_path / "stub-agent.sh",
                       "W=\"$MINERU_HOME\"\nTODAY=$(date +%%Y-%%m-%%d)\n"
                       "case \" $* \" in *' --agent '*) ;; *)\n"
                       "  { pwd; for a in \"$@\"; do echo \"ARG:$a\"; done; } > %s\n%s\nexit $?;;\nesac\n"
                       "{ pwd; for a in \"$@\"; do echo \"ARG:$a\"; done; } > %s\n%s\n"
                       % (research_record, research_body, record, agent_body))
    deliveries = tmp_path / "deliveries.txt"
    write_stub(tmp_path / "deliver.sh",
               "if [ \"$1\" = \"--raw\" ]; then echo \"RAW:$2\" >> %s; elif [ \"$1\" = \"--plain-file\" ]; then echo \"PLAIN:$2\" >> %s; cat \"$2\" >> %s; echo >> %s; else echo \"FILE:$1\" >> %s; fi\n"
               % (deliveries, deliveries, deliveries, deliveries, deliveries))
    environment = dict(os.environ, WORKSPACE=str(workspace), MINERU_HOME=str(workspace), CC_BIN=str(agent),
                       DELIVER_BIN=str(tmp_path / "deliver.sh"), HOME=str(tmp_path))
    environment.pop("PYTHONPATH", None)
    environment.update(extra_env or {})
    return subprocess.run(["/bin/bash", str(TRIGGER)], env=environment, capture_output=True, text=True, timeout=timeout)


def read_or_empty(path: Path) -> str:
    """File text or "" when absent."""
    return path.read_text() if path.exists() else ""
