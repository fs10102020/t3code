#!/usr/bin/env python3
"""Claude Code & Codex SessionStart hook: injects frozen MEMORY.md + USER.md snapshot.

Follows Hermes Agent's frozen-snapshot invariant: memory is loaded ONCE at
session startup so mid-session memory writes persist to disk without mutating
the active prompt or invalidating the prefix cache.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS_DIR))

from self_improvement_core import render_frozen_memory_message  # noqa: E402


def main() -> int:
    try:
        _ = sys.stdin.read()
        message = render_frozen_memory_message()
        if not message:
            print("{}")
            return 0
        payload = {
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": message,
            }
        }
        print(json.dumps(payload, ensure_ascii=False))
        return 0
    except Exception:
        print("{}")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
