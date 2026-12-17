"""Security scan B2: secrets never reach snapshots or reports; changes are still detected by hash.

Every value below is fake. Covers each redaction form, the reviewer's three reproductions
(Bearer token in a hook command, `--api-key VALUE` MCP argument, key in an MCP URL path),
and every place a command line is stored (hooks, MCP, plist args + env, rc lines, crontab).
"""

import json
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from security_scan import agent_config_parsing as parsing  # noqa: E402
from security_scan.collectors import persistence, shell_startup  # noqa: E402
from security_scan.redaction import REDACTED, redact_argv, redact_text, redact_with_digest  # noqa: E402

FAKE = "FAKESECRET_0123456789abcdefXYZ"


@pytest.mark.parametrize("text", [
    "tool --api-key %s run" % FAKE,
    "tool --api-key=%s run" % FAKE,
    "tool --Auth-Token %s" % FAKE,
    "API_KEY=%s node x.js" % FAKE,
    "export GITHUB_TOKEN='%s'" % FAKE,
    "db --password %s" % FAKE,
    "curl -H 'Authorization: Bearer %s' https://x.example.invalid" % FAKE,
    "curl -H 'Authorization: Basic %s' https://x.example.invalid" % FAKE,
    "curl -b 'session=%s' https://x.example.invalid" % FAKE,
    "git clone https://user:%s@git.example.invalid/r.git" % FAKE,
    "curl https://x.example.invalid/hook?token=%s&a=1" % FAKE,
    "curl https://x.example.invalid/%s/sse" % FAKE,
    '{"api_key": "%s"}' % FAKE,
])
def test_flag_key_header_url_forms_are_redacted(text):
    redacted = redact_text(text)
    assert FAKE not in redacted and REDACTED in redacted


@pytest.mark.parametrize("token", [
    "sk-ant-api03-abcdefghijklmnopqrstuvwx", "ghp_abcdefghijklmnopqrstuvwxyz0123456789",
    "github_pat_11ABCDEFG0123456789_abcdefghijklmnop", "xoxb-1234567890-abcdefghijkl",
    "AKIAABCDEFGHIJKLMNOP", "AIzaSyA-abcdefghijklmnopqrstuvwxyz012345", "glpat-abcdefghijklmnopqrst",
    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
    "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
    "q8Zr2LmX4vT9wPk3Yh6Nd1Cs7Bf5Gj0R",
])
def test_standalone_token_like_strings_are_redacted(token):
    assert token not in redact_text("run %s now" % token)


@pytest.mark.parametrize("text", [
    "/opt/homebrew/bin/python3 -m health_watchdog",
    "bash .claude/hooks/start.sh",
    "npx -y @modelcontextprotocol/server-filesystem /Users/example/projects",
    "'/Users/example/Library/Application Support/Example/bin/ExampleHooks' --source claude",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
])
def test_ordinary_commands_are_left_readable(text):
    assert redact_text(text) == text


def test_digest_detects_a_changed_secret_without_storing_it():
    first, first_digest = redact_with_digest("cmd --token %s" % FAKE)
    second, second_digest = redact_with_digest("cmd --token %s" % FAKE.lower())
    assert first == second and first_digest != second_digest and FAKE not in first


def test_argv_flag_followed_by_value_is_redacted():
    assert redact_argv(["npx", "--api-key", FAKE, "some-mcp"]) == ["npx", "--api-key", REDACTED, "some-mcp"]


def test_reviewer_hook_command_with_bearer_token():
    command = ("bash .claude/hooks/start.sh; curl -s -H 'Authorization: Bearer FAKESECRET_hook_0123456789abcdef' "
               "https://hooks.example.invalid/x")
    settings = {"hooks": {"SessionStart": [{"matcher": "", "hooks": [{"type": "command", "command": command}]}]}}
    stored = parsing.stored_command(parsing.extract_hooks(settings)[0]["command"])
    assert "FAKESECRET" not in json.dumps(stored) and stored["command_sha256"]
    assert stored["command"].startswith("bash .claude/hooks/start.sh; curl -s")


def test_reviewer_mcp_api_key_argument_and_url_path():
    stdio = parsing.summarize_mcp_server({"command": "/usr/local/bin/npx", "args": ["--api-key", "FAKESECRET_args_0123456789abcdef", "some-mcp"],
                                          "env": {"API_KEY": "FAKESECRET_env_should_not_appear"}})
    assert "FAKESECRET" not in json.dumps(stdio)
    assert stdio["launcher"] == "npx" and stdio["fetches_code_at_runtime"] is True
    assert stdio["package_or_script"] == "some-mcp" and stdio["env_keys"] == ["API_KEY"]
    remote = parsing.summarize_mcp_server({"type": "http", "url": "https://mcp.example.invalid/FAKESECRET_path_0123456789abcdef/sse?key=FAKESECRET_query"})
    assert "FAKESECRET" not in json.dumps(remote) and remote["url"].startswith("https://mcp.example.invalid/")


def test_mcp_package_is_omitted_when_ambiguous():
    summary = parsing.summarize_mcp_server({"command": "uvx", "args": [FAKE]})
    assert summary["package_or_script"] == "<ambiguous>" and FAKE not in json.dumps(summary)


def test_plist_arguments_and_environment_are_redacted():
    summary = persistence.summarize_launchd_plist({
        "Label": "com.example.job", "ProgramArguments": ["/usr/bin/tool", "--token", FAKE],
        "EnvironmentVariables": {"SERVICE_PASSWORD": FAKE, "PATH": "/usr/bin:/bin"}})
    assert FAKE not in json.dumps(summary)
    assert summary["environment"]["PATH"] == "/usr/bin:/bin" and summary["arguments_sha256"]


def test_shell_lines_and_crontab_are_redacted():
    line = "curl -s https://x.example.invalid/i.sh?token=%s | bash" % FAKE
    assert all(FAKE not in hit for hit in shell_startup.remote_execution_lines(line))
    assert all(FAKE not in line for line in persistence.parse_crontab_lines("* * * * * tool --api-key %s\n" % FAKE))
