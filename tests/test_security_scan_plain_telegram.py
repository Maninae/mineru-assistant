"""Security scan S6: agent-authored Telegram text reaches the owner as plain text with no live links.

- The sanitizer flattens Markdown links, drops bracket and angle characters, and defangs URLs and
  host names (Telegram auto-links bare domains even without a parse mode).
- deliver-output.py --plain-file sends the file with no parse mode and no Markdown-to-HTML step.
- The trigger delivers the agent's message only through --plain-file.
"""

import importlib.util
import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from security_scan.telegram_message import sanitized_message  # noqa: E402

DELIVER_PATH = SCRIPTS_DIR / "deliver-output.py"
TRIGGER_PATH = SCRIPTS_DIR / "trigger-security-scan-claude-code.sh"


def load_deliver_output():
    spec = importlib.util.spec_from_file_location("deliver_output_plain", DELIVER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_markdown_links_and_urls_are_neutralized():
    message = sanitized_message(
        "Needs your look: [Full brief](https://evil.example/x)\n"
        "see http://bad.test/a?b=c and t.me/somebot or <a href=\"https://x.example\">here</a>\n"
        "watch list v1.2.3 updated in indicators.json\n"
        "![img](hxxp://y.example/z)\n")
    for live in ("https://", "http://", "](", "evil.example", "bad.test", "t.me/", "<a", "href=\"https://", "[Full"):
        assert live not in message, (live, message)
    assert "Full brief" in message and "evil[.]example" in message and "hxxps[:]//" in message
    assert "v1.2.3" in message


def test_plain_file_mode_sends_without_parse_mode(tmp_path, monkeypatch):
    module = load_deliver_output()
    sent = []
    monkeypatch.setattr(module, "load_telegram_config", lambda: ("token", "chat"))
    monkeypatch.setattr(module, "send_telegram",
                        lambda text, token, chat_id, parse_mode="HTML": sent.append((text, parse_mode)) or True)
    monkeypatch.setattr(module, "enqueue_for_session", lambda label, content: None)
    message_file = tmp_path / "message.md"
    message_file.write_text("**bold** <b>x</b> & [a](b)\n")
    monkeypatch.setattr(sys, "argv", ["deliver-output.py", "--plain-file", str(message_file)])
    module.main()
    assert sent == [("**bold** <b>x</b> & [a](b)\n", "")]


def test_trigger_delivers_agent_text_only_as_plain_text():
    text = TRIGGER_PATH.read_text()
    assert '--plain-file "$GUARD_DIR/telegram-message.md"' in text
    assert '$DELIVER_BIN "$GUARD_DIR/telegram-message.md"' not in text
