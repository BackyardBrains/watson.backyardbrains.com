#!/usr/bin/env python3
"""
"What's next" gets the note the right brain job wrote for that question.

Search cannot find it: the question shares no words with the note. The brief
picks the newest note that opens with the tag, and leaves every other request alone.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path


def main() -> int:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    try:
        import httpx  # noqa: F401
    except ImportError:
        print("SKIP: needs the service's packages (runs in the container image).")
        return 0

    with tempfile.TemporaryDirectory() as tmp:
        os.environ.update(DATA_PATH=tmp, MEMORY_API_KEY="x", WATSON_CAPTURE_QUALITY_DB=str(Path(tmp) / "quality.sqlite3"))
        import memory_client as mc

        notes = [
            {"capture_id": 9, "created_at": "2026-12-28T12:00:00", "raw_content": "A rule that mentions [briefing][right-brain][next-up] further in"},
            {"capture_id": 7, "created_at": "2026-12-27T22:15:00", "raw_content": "[briefing][right-brain][next-up] Sun evening\nNext up: send Kayla the check"},
            {"capture_id": 8, "created_at": "2026-12-28T07:15:00", "raw_content": "[project: operations] [briefing][right-brain][next-up] Mon morning\nNext up: Chapter 1"},
        ]
        asked: list[tuple[str, dict | None]] = []

        def fake_get(path, params=None):
            asked.append((path, params))
            if path == "/v1/brief":
                return {"status": "ok", "evidence": []}
            if fake_get.down:
                raise RuntimeError("search is down")
            return notes

        fake_get.down = False
        mc._get = fake_get

        for question in ("What's next?", "whats next", "What is next for me today", "ok what’s up next", "next up", "What should I do now?",
                         "what do I need to do today", "what should I focus on", "where do I start", "What's on my plate", "plan my day", "catch me up"):
            brief = mc.get_memory_brief(question)
            assert brief["next_up"]["capture_id"] == 8 and "Chapter 1" in brief["next_up"]["content"], (question, brief)
        for question in ("", "draft a reply to Kate", "what is the next lens size", "when is the next Troop 5 meeting", "what did I promise Tim"):
            asked.clear()
            assert "next_up" not in mc.get_memory_brief(question) and len(asked) == 1, question

        # The brief matters more than the note: it still arrives when the note cannot be found.
        fake_get.down = True
        assert mc.get_memory_brief("what's next") == {"status": "ok", "evidence": []}
        fake_get.down = False
        notes[:] = notes[:1]
        assert "next_up" not in mc.get_memory_brief("what's next")
    print("ok: what's next returns the prepared note")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
