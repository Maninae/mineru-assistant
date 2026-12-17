"""Security scan S8: the home directory is shown as `~` in every snapshot field, identities included."""

import json
import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from security_scan.home_paths import tildify_value  # noqa: E402
from security_scan.model import CollectorResult, make_item, make_violation  # noqa: E402
from security_scan.scan_pipeline import section_of  # noqa: E402

HOME = Path("/Users/example")


def test_every_field_of_a_section_shows_home_as_tilde():
    result = CollectorResult(
        items=[make_item("launchd|user-agents|/Users/example/Library/LaunchAgents/x.plist", "user-agents",
                         {"program_arguments": ["/bin/bash", "/Users/example/bin/job.sh"], "cwd": "/Users/example"},
                         {"path": "/Users/example/Library/LaunchAgents/x.plist"})],
        violations=[make_violation("rule", "/Users/example/.netrc", "/Users/example/.netrc is readable", {"p": "/Users/example/.netrc"})],
        errors=["cannot read /Users/example/.zshrc"], notes=["walked /Users/example/Developer"])
    section = section_of(result, HOME)
    text = json.dumps(section)
    assert "/Users/example" not in text
    assert section["items"][0]["id"] == "launchd|user-agents|~/Library/LaunchAgents/x.plist"
    assert section["items"][0]["facts"]["cwd"] == "~"


def test_prefix_of_another_account_is_not_rewritten():
    assert tildify_value(["/Users/examples/x", "/Users/example2"], HOME) == ["/Users/examples/x", "/Users/example2"]
    assert tildify_value({"/Users/example/k": "'/Users/example/a b' --x"}, HOME) == {"~/k": "'~/a b' --x"}
