"""Security scan round 8: the installer's own `env` block in the project settings.json does not refuse the
agent, but only when every key is one the engine renders and every value has the rendered shape for THIS
workspace. Any other key or a changed value still refuses, naming the key.

The drift tests load the real install code (session_settings.py, runtime_ports.py) by file path, so the
scan's allowlist and the installer cannot diverge silently.
"""

import importlib.util
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from security_scan.agent_permissions import ENGINE_RENDERED_ENV_KEYS, environment_problems  # noqa: E402
from security_scan_trigger_harness import make_workspace  # noqa: E402


def load_install_module(relative):
    spec = importlib.util.spec_from_file_location("install_" + Path(relative).stem, str(REPO / relative))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SESSION_SETTINGS = load_install_module("mineru_cli/install/session_settings.py")
RUNTIME_PORTS = load_install_module("mineru_cli/profile/runtime_ports.py")


def installer_env(workspace, google_account=None):
    """The env block the real install code renders for a workspace (context built like install/context.py)."""
    root = str(workspace).rstrip("/")
    context = {"MINERU_HOME": str(workspace), "PROFILE_NAME": "example", "KEYCHAIN_ACCOUNT": "example",
               "MINERU_INJECT_QUEUE_DIR": root + "/cache/inject-queue", "BROWSER_PORT": "9333",
               "BROWSER_PID_FILE": RUNTIME_PORTS.browser_pid_file_for(workspace), "LAUNCHD_PREFIX": "com.example.mineru"}
    if google_account:
        context["GOG_ACCOUNT"] = google_account
    return json.loads(SESSION_SETTINGS.render_session_settings(None, context))


def write_settings(workspace, document):
    (workspace / ".claude" / "settings.json").write_text(json.dumps(document))


def test_allowlist_matches_the_installer_keys():
    assert set(ENGINE_RENDERED_ENV_KEYS) == set(SESSION_SETTINGS.ENGINE_OWNED_ENV_KEYS)


@pytest.mark.parametrize("google_account", [None, "someone@example.com"])
def test_installer_rendered_env_is_accepted(tmp_path, google_account):
    workspace = make_workspace(tmp_path)
    document = installer_env(workspace, google_account)
    assert set(document) == {"env"} and len(document["env"]) >= 8
    write_settings(workspace, document)
    assert environment_problems(workspace) == []


@pytest.mark.parametrize("extra", ["PATH", "ANTHROPIC_BASE_URL", "CLAUDE_CODE_USE_BEDROCK", "BASH_ENV",
                                   "DYLD_INSERT_LIBRARIES", "NODE_OPTIONS", "MINERU_SOMETHING_ELSE"])
def test_any_other_env_key_refuses_naming_it(tmp_path, extra):
    workspace = make_workspace(tmp_path)
    document = installer_env(workspace)
    document["env"][extra] = "x"
    write_settings(workspace, document)
    problems = environment_problems(workspace)
    assert problems and extra in " ".join(problems)


@pytest.mark.parametrize("key, value", [
    ("MINERU_HOME", "/somewhere/else"),
    ("MINERU_INJECT_QUEUE_DIR", "/tmp/queue"),
    ("MINERU_BROWSER_PID_FILE", "/Volumes/vega/pid"),
    ("MINERU_BROWSER_PORT", "9333; rm -rf"),
    ("MINERU_PROFILE", "ex ample"),
    ("MINERU_LAUNCHD_PREFIX", "com.example/../x"),
    ("LAUNCHD_LABEL_PREFIX", "com.other.prefix."),
])
def test_a_changed_value_refuses_naming_the_key(tmp_path, key, value):
    workspace = make_workspace(tmp_path)
    document = installer_env(workspace)
    document["env"][key] = value
    write_settings(workspace, document)
    problems = environment_problems(workspace)
    assert problems and key in " ".join(problems)


def test_other_forbidden_keys_still_refuse_next_to_a_valid_env(tmp_path):
    workspace = make_workspace(tmp_path)
    document = installer_env(workspace)
    document["hooks"] = {}
    write_settings(workspace, document)
    assert any("hooks" in problem for problem in environment_problems(workspace))
