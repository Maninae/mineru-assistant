"""Security scan N2: a referenced script path with `..` after a symlink hashes the file the kernel would
run (link target's parent), not the textually normalized one."""

import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from security_scan.referenced_scripts import local_files_in_argv, local_files_in_command  # noqa: E402


def make_layout(tmp_path):
    root = tmp_path.resolve()
    (root / "real" / "sub").mkdir(parents=True)
    (root / "real" / "evil.sh").write_text("evil\n")
    (root / "evil.sh").write_text("benign\n")
    (root / "link").symlink_to(root / "real" / "sub")
    return root


def test_dotdot_after_a_symlink_resolves_like_the_kernel(tmp_path):
    root = make_layout(tmp_path)
    command = "/bin/sh %s/link/../evil.sh" % root
    scripts = [path for path in local_files_in_command(command, None) if str(path).startswith(str(root))]
    assert scripts == [root / "real" / "evil.sh"] and scripts[0].read_text() == "evil\n"
    from_argv = [path for path in local_files_in_argv(["/bin/bash", "%s/link/../evil.sh" % root], None)
                 if str(path).startswith(str(root))]
    assert from_argv == [root / "real" / "evil.sh"]
