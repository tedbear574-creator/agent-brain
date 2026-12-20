#!/usr/bin/env python3
"""SessionStart hook: phone replies waiting in the global KB's inbox. Prints nothing when there are none, and
nothing for delegated workers (env CCDESK_ROLE set), whose context is their brief."""
import os
import sys

INBOX_MD = os.path.join(os.path.expanduser("~"), ".claude", "global-kb", "inbox.md")


def main():
    if os.environ.get("CCDESK_ROLE"):
        return
    try:
        with open(INBOX_MD, encoding="utf-8") as f:
            lines = [ln for ln in f.read().splitlines() if ln.startswith("- ")]
    except OSError:
        return
    if lines:
        text = ("[INBOX] Phone replies awaiting processing (inbox.md: act on each, then delete the line):\n"
                + "\n".join(lines) + "\n")
        sys.stdout.buffer.write(text.encode("utf-8"))


if __name__ == "__main__":
    main()
