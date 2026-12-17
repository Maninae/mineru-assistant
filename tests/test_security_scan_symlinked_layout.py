"""Security scan round 9: the agent's permission rules work in a real install, where `security/` and
`briefs_security/` are links into `profiles/<name>/` and `scripts/*` and the agent definition are links into
the engine checkout. Claude Code matches rules against both the path as written and the resolved path,
so every allow and deny rule is emitted in both forms, and agent setup refuses a layout whose links
resolve onto a removable volume or outside the workspace and engine roots."""

import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
REPO = SCRIPTS_DIR.parent
sys.path.insert(0, str(SCRIPTS_DIR))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from security_scan.agent_permissions import agent_settings, environment_problems  # noqa: E402
from security_scan_trigger_harness import make_workspace  # noqa: E402

TODAY = "2026-01-02"


def rules(workspace, tmp_path):
    settings = agent_settings(workspace, TODAY, tmp_path / "home")
    return settings["permissions"]["allow"], settings["permissions"]["deny"]


def test_harness_workspace_has_the_installed_layout(tmp_path):
    workspace = make_workspace(tmp_path)
    for name in ("security", "briefs_security"):
        assert (workspace / name).is_symlink()
        assert (workspace / name).resolve() == (workspace / "profiles" / "example" / name).resolve()
    assert (workspace / "scripts" / "security_scan").is_symlink()


def test_every_rule_comes_in_link_and_resolved_form(tmp_path):
    workspace = make_workspace(tmp_path)
    allow, deny = rules(workspace, tmp_path)
    real_security = (workspace / "profiles" / "example" / "security").resolve()
    real_briefs = (workspace / "profiles" / "example" / "briefs_security").resolve()
    for rule in ("Read(/%s/security/**)" % workspace, "Read(/%s/**)" % real_security,
                 "Read(/%s/briefs_security/**)" % workspace, "Read(/%s/**)" % real_briefs,
                 "Edit(/%s/briefs_security/security-scan-%s.md)" % (workspace, TODAY),
                 "Edit(/%s/security-scan-%s.md)" % (real_briefs, TODAY),
                 "Edit(/%s/security/SECURITY-FAQ.md)" % workspace, "Edit(/%s/SECURITY-FAQ.md)" % real_security,
                 "Edit(/%s/indicators.json)" % real_security):
        assert rule in allow, rule
    for rule in ("Edit(/%s/security/baseline.json)" % workspace, "Edit(/%s/baseline.json)" % real_security,
                 "Edit(/%s/approvals.log)" % real_security,
                 "Edit(/%s/**)" % (REPO / "scripts").resolve(), "Edit(/%s/**)" % (REPO / "engine").resolve(),
                 "Edit(/%s/**)" % (SCRIPTS_DIR / "security_scan").resolve()):
        assert rule in deny, rule


def test_bash_rules_name_only_the_workspace_wrapper(tmp_path):
    # The wrapper finds its workspace from the path it was invoked by, so only that form is allowed.
    workspace = make_workspace(tmp_path)
    allow, _deny = rules(workspace, tmp_path)
    bash = [rule for rule in allow if rule.startswith("Bash(")]
    assert bash and all(rule.startswith("Bash(%s/scripts/security-scan-tool.sh " % workspace)
                        or rule == "Bash(%s/scripts/security-scan-tool.sh check-indicators)" % workspace
                        or rule == "Bash(%s/scripts/security-scan-tool.sh pending)" % workspace for rule in bash)


def test_a_link_resolving_outside_the_workspace_and_engine_refuses(tmp_path):
    workspace = make_workspace(tmp_path)
    assert environment_problems(workspace) == []
    elsewhere = tmp_path / "elsewhere-security"
    elsewhere.mkdir()
    (workspace / "security").unlink()
    (workspace / "security").symlink_to(elsewhere)
    problems = environment_problems(workspace)
    assert any("security" in problem and "outside" in problem for problem in problems), problems


def test_repointing_a_link_during_the_agent_step_trips_the_fingerprint(tmp_path):
    from security_scan_trigger_harness import read_or_empty, run_trigger
    workspace = make_workspace(tmp_path)
    # Same bytes, different target: only the link itself changed.
    repoint = ('cp -Rp "$W/profiles/example/security" "$W/profiles/example/security-copy"\n'
               'rm "$W/security" && ln -s "$W/profiles/example/security-copy" "$W/security"\n')
    completed = run_trigger(tmp_path, workspace, repoint)
    assert completed.returncode != 0
    assert "code, instructions" in read_or_empty(tmp_path / "deliveries.txt")
