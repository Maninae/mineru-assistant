"""Security scan P1: short secrets are redacted too, in every form the reviewer listed, and no
unredacted copy reaches any output (snapshot, raw report, stdout/stderr, inspect, plist rendering).

All values are fake. SHORT is deliberately short and low-entropy so only the structural rules
(names, headers, flags, client options, nested shell strings) can catch it.
"""

import json
import os
import plistlib
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from security_scan import __main__ as cli  # noqa: E402
from security_scan import scan_pipeline  # noqa: E402
from security_scan.collectors import agent_configuration, persistence  # noqa: E402
from security_scan.redaction import redact_argv, redact_text  # noqa: E402

SHORT = "hunter2-Prod"
MARK = "Zq9fake7Secret"

REVIEWER_CASES = [
    'curl -H "X-Api-Key: %s" https://api.example.invalid' % SHORT,
    "curl -H X-Api-Key:%s https://x.example.invalid" % SHORT,
    "TOKEN=%s cmd" % SHORT,
    "PASSWORD=%s cmd" % SHORT,
    "SECRET=%s run" % SHORT,
    "API_KEY=%s run" % SHORT,
    "curl --header=Authorization:%s u" % SHORT,
    'curl -H "Cookie: sid=%s" u' % SHORT,
    'curl -H "PRIVATE-TOKEN: %s" u' % SHORT,
    'curl -H "Proxy-Authorization: Basic %s" u' % SHORT,
    "curl -u admin:%s https://x.example.invalid" % SHORT,
    "curl --user admin:%s https://x.example.invalid" % SHORT,
    "git clone https://admin:%s@github.com/a/b" % SHORT,
    "aws configure set x wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
    "sshpass -p %s ssh host" % SHORT,
    "mysql -uroot -p%s db" % SHORT,
    "mysql -u root -p %s db" % SHORT,
    "tool --pass %s" % SHORT,
    "tool --password=%s" % SHORT,
    "tool --passphrase %s" % SHORT,
    "node srv.js '{\"apiKey\":\"%s\"}'" % SHORT,
    '{"access_token": "%s"}' % SHORT,
    "sh -c 'export OPENAI_API_KEY=%s; run'" % SHORT,
    "bash -c \"DB_PASSWORD=%s ./start\"" % SHORT,
    "bash <<< 'curl -H \"Private-Token: %s\" u'" % SHORT,
    "app --config eyJ0b2tlbiI6Ilpx%s==" % SHORT.replace("-", ""),
    "PGPASSWORD=%s psql" % SHORT,
    "docker run -e DB_PASS=%s img" % SHORT,
    "curl https://hooks.slack.com/services/T000/B000/%s" % SHORT,
    "redis-cli -u redis://:%s@host:6379" % SHORT,
    "redis-cli -a %s ping" % SHORT,
]


@pytest.mark.parametrize("text", REVIEWER_CASES)
def test_reviewer_forms_are_redacted_at_any_length(text):
    redacted = redact_text(text)
    assert SHORT not in redacted and "hunter2" not in redacted, redacted
    assert "wJalrXUtnFEMI" not in redacted and "EXAMPLEKEY" not in redacted


def test_argv_forms():
    assert SHORT not in " ".join(redact_argv(["npx", "-y", "srv", "--pass", SHORT, "--token=" + SHORT]))
    assert SHORT not in " ".join(redact_argv(["/usr/local/bin/mysql", "-u", "root", "-p", SHORT]))
    assert SHORT not in " ".join(redact_argv(["sshpass", "-p", SHORT, "ssh", "host"]))
    assert redact_argv(["/usr/local/bin/server", "-p", "8080"]) == ["/usr/local/bin/server", "-p", "8080"]


def test_no_unredacted_copy_reaches_any_output(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / "settings.json").write_text(json.dumps({"hooks": {"SessionStart": [{"matcher": "", "hooks": [
        {"type": "command", "command": "curl -H 'X-Api-Key: %s' https://x.example.invalid; TOKEN=%s run" % (MARK, MARK)}]}]}}))
    agents = tmp_path / "LaunchAgents"
    agents.mkdir()
    with open(agents / "com.example.job.plist", "wb") as handle:
        plistlib.dump({"Label": "com.example.job", "ProgramArguments": ["/usr/bin/true", "--pass", MARK],
                       "EnvironmentVariables": {"DB_PASS": MARK}}, handle)
    monkeypatch.setattr(persistence, "LAUNCHD_DIRECTORIES", {"user-agents": agents})
    monkeypatch.setattr(scan_pipeline, "build_context", lambda context, max_depth: {"fake": 0.0})
    monkeypatch.setattr(scan_pipeline.collectors, "registered_collectors",
                        lambda: [("agent_configuration", agent_configuration.collect, 30), ("persistence", persistence.collect, 30)])
    monkeypatch.setattr(scan_pipeline, "prune_dated_files", lambda directory, prefix, keep: [])
    monkeypatch.setattr(cli, "today_text", lambda: "2026-01-02")
    monkeypatch.setattr(cli.Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("MINERU_HOME", str(tmp_path / "ws"))
    assert cli.main(["init"]) == 0
    (home / ".claude" / "settings.json").write_text((home / ".claude" / "settings.json").read_text().replace("run", "run2"))
    cli.main(["scan"])
    report = json.loads((tmp_path / "ws" / "cache" / "security-scan" / "raw" / "security-scan-raw__date=2026-01-02.json").read_text())
    for finding in report["findings"]:
        cli.main(["inspect", finding["id"]])
    cli.main(["pending"])
    captured = capsys.readouterr()
    assert MARK not in captured.out + captured.err
    for path in (tmp_path / "ws").rglob("*"):
        if path.is_file():
            assert MARK not in path.read_text(errors="replace"), path
