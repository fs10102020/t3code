#!/usr/bin/env python3
"""Antigravity SessionStart hook: injects frozen MEMORY.md + USER.md snapshot.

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

from memory_store import MemoryStore  # noqa: E402


def main() -> int:
    try:
        # Consume stdin cleanly (SessionStart payload)
        _ = sys.stdin.read()
        store = MemoryStore()
        block = store.render_prompt_block().strip()
        if not block:
            print("{}")
            return 0
        mem_cli = SCRIPTS_DIR / "memory_store.py"
        message = (
            "[Hermes Self-Improvement — Frozen Session-Start Memory Snapshot]\n"
            "Loaded once at session start (prefix-cache stable). Mid-session updates persist to disk for the next session.\n"
            f"Update via: python3 {mem_cli} <add|patch|remove|batch> --target <memory|user> ...\n\n"
            f"{block}"
        )
        payload = {
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": message,
                    }
                }
            ]
        }
        print(json.dumps(payload, ensure_ascii=False))
        return 0
    except Exception:
        # Fail open: never block session startup
        print("{}")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
