#!/usr/bin/env python3
"""
Watson's get_capture MCP tool opens captures by ID.

Greg and other agents cite capture IDs ("open capture 115738"); search does not
match an ID, so chat assistants need a direct fetch. Uses a stand-in for the
Memory API.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path


def main() -> int:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    try:
        import httpx
        import fastmcp  # noqa: F401
    except ImportError:
        print("SKIP: needs the service's packages (runs in the container image).")
        return 0

    with tempfile.TemporaryDirectory() as tmp:
        os.environ.update(DATA_PATH=tmp, API_SECRET="test-secret", MEMORY_API_KEY="x",
                          WATSON_CAPTURE_QUALITY_DB=str(Path(tmp) / "quality.sqlite3"))
        import memory_client as mc
        import main as watson  # type: ignore

        store = {
            115738: {"id": 115738, "capture_id": 115738, "raw_content": "Handoff: shelf lights", "project_slug": None,
                     "source": "codex", "created_at": "2026-12-16T13:56:21", "memory_status": "active",
                     "superseded_by_capture_id": None, "content_hash": "x", "ingestion_key": "y"},
            100: {"id": 100, "capture_id": 100, "raw_content": "old", "memory_status": "superseded",
                  "superseded_by_capture_id": 101},
        }
        asked: list[str] = []

        def fake_get(path, params=None):
            asked.append(path)
            cid = int(path.rsplit("/", 1)[1])
            if cid not in store:
                req = httpx.Request("GET", "http://m" + path)
                raise httpx.HTTPStatusError("404", request=req, response=httpx.Response(404, request=req))
            return store[cid]

        mc._get = fake_get

        try:
            watson.get_capture(capture_id=115738)
            raise AssertionError("get_capture must need the key")
        except ValueError as exc:
            assert "privateKey" in str(exc)

        one = watson.get_capture(capture_id=115738, privateKey="test-secret")["captures"]
        assert len(one) == 1 and one[0]["found"] and one[0]["raw_content"] == "Handoff: shelf lights", one
        assert "ingestion_key" not in one[0] and "content_hash" not in one[0]
        assert one[0]["watson_status"] == "active", one

        many = watson.get_capture(capture_id=100, capture_ids=[115738, 100, 999], privateKey="test-secret")["captures"]
        assert [c["capture_id"] for c in many] == [100, 115738, 999], many
        assert many[0]["memory_status"] == "superseded" and many[0]["superseded_by_capture_id"] == 101
        assert many[2] == {"capture_id": 999, "found": False, "error": "no capture with this ID"}
        assert asked[-3:] == ["/v1/captures/100", "/v1/captures/115738", "/v1/captures/999"], asked

        for bad in ({}, {"capture_ids": list(range(21))}):
            try:
                watson.get_capture(privateKey="test-secret", **bad)
                raise AssertionError(f"should refuse {bad}")
            except ValueError:
                pass

    print("OK: get_capture opens captures by ID and marks missing or superseded ones.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
