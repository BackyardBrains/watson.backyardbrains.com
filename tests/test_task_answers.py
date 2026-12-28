#!/usr/bin/env python3
"""
Regression test: an answer Greg gives on a Today item has to stick.

Covers the failures behind the November 2026 "I marked it done and it is red
again" reports: answers that never reached the disposition store, answers lost
when the next dashboard packet repeated the item, decisions left as notes with
no owner, open tasks hidden by a status-vocabulary filter, and live projects
hidden because their status prose contained a word like "merged".

Uses a temporary state directory and an in-memory stand-in for the Memory API.
"""

from __future__ import annotations

import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path


class NotFound(Exception):
    """Shaped like httpx.HTTPStatusError for a 404."""

    class response:  # noqa: N801
        status_code = 404


class FakeMemory:
    def __init__(self) -> None:
        self.down: set[str] = set()  # path prefixes that fail as if Memory were unreachable
        self.tasks: dict[int, dict] = {}
        self.projects: dict[str, dict] = {}
        self.captures: list[dict] = []
        self.snapshot: dict | None = None
        self.task_queries: list[dict] = []
        self.next_task_id = 700
        self.next_capture_id = 114000

    def add_task(self, task_id: int, description: str, status: str = "To Do", **extra) -> dict:
        row = {"id": task_id, "description": description, "status": status, "attention_state": "active",
               "snooze_until": None, "due_date": None, "partOf": None, "@id": f"byb:task/{task_id}", **extra}
        self.tasks[task_id] = row
        return row

    def _check_up(self, path: str) -> None:
        if any(path.startswith(prefix) for prefix in self.down):
            raise RuntimeError(f"Memory unreachable for {path}")

    def get(self, path: str, params: dict | None = None):
        params = params or {}
        self._check_up(path)
        if path == "/v1/projects":
            state = params.get("state") or ("all" if params.get("include_closed") else "active")
            if state in {"all", "any"}:
                return list(self.projects.values())
            return [row for row in self.projects.values() if row["lifecycle_state"] == state]
        if path.startswith("/v1/projects/"):
            slug = path.rsplit("/", 1)[1]
            if slug not in self.projects:
                raise NotFound()
            return self.projects[slug]
        if path == "/v1/tasks":
            self.task_queries.append(dict(params))
            rows = list(self.tasks.values())
            if params.get("include_complete") is False:
                rows = [row for row in rows if not any(word in row["status"].lower() for word in ("done", "complete", "dropped", "closed"))]
            if params.get("status"):
                rows = [row for row in rows if str(params["status"]).lower() in row["status"].lower()]
            return rows[: int(params.get("limit") or 50)]
        if path.startswith("/v1/tasks/"):
            task_id = int(path.rsplit("/", 1)[1])
            if task_id not in self.tasks:
                raise NotFound()
            # The real endpoint returns the bare row, without the list-only fields.
            return {key: value for key, value in self.tasks[task_id].items() if key not in {"partOf", "@id", "dueDate"}}
        if path == "/v1/agents/status/latest":
            return {"statuses": [self.snapshot] if self.snapshot else []}
        if path == "/v1/search":
            return [{"capture_id": self.next_capture_id - 1, "id": self.next_capture_id - 1}]
        if path == "/v1/events":
            return []
        raise AssertionError(f"unexpected GET {path}")

    def post(self, path: str, json: dict, params: dict | None = None, timeout: int = 30):
        self._check_up(path)
        if path == "/v1/captures":
            capture = {"capture_id": self.next_capture_id, "id": self.next_capture_id, **json}
            self.next_capture_id += 1
            self.captures.append(capture)
            return capture
        if path == "/v1/tasks":
            row = self.add_task(self.next_task_id, json["description"], json.get("status") or "To Do")
            row["project_id"] = json.get("project_id")
            self.next_task_id += 1
            return row
        raise AssertionError(f"unexpected POST {path}")

    def patch(self, url: str, headers=None, json=None, timeout=30):
        self._check_up("/v1/tasks/")
        task_id = int(url.rsplit("/", 1)[1])
        self.tasks[task_id].update(json or {})
        row = self.tasks[task_id]

        class Response:
            def raise_for_status(self) -> None:
                return None

            def json(self) -> dict:
                return row

        return Response()


def red_packet(items: list[dict], generated_at: str | None = None) -> dict:
    stamp = generated_at or datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    return {"agent_id": "watson", "generated_at": stamp, "blocks": [{"type": "actions", "title": "Red", "items": items}]}


def main() -> int:
    repo_root = Path(__file__).resolve().parent.parent
    sys.path.insert(0, str(repo_root))

    with tempfile.TemporaryDirectory() as tmp:
        os.environ["DATA_PATH"] = tmp
        os.environ["WATSON_CAPTURE_QUALITY_DB"] = str(Path(tmp) / "quality.sqlite3")
        os.environ["WATSON_TASK_STATE_DB"] = str(Path(tmp) / "task_state.sqlite3")
        try:
            import httpx  # noqa: F401
        except ImportError:  # deploy.sh runs on the host, outside the image
            import types
            sys.modules["httpx"] = types.ModuleType("httpx")
        import memory_client as mc  # type: ignore
        from task_state import answer_task_key  # type: ignore

        memory = FakeMemory()
        mc._get = memory.get
        mc._post = memory.post
        mc.httpx.patch = memory.patch
        mc.get_reconciliation_cadence = lambda agent_id="watson": {"status": "stubbed"}

        def shown() -> tuple[list[str], dict[str, str]]:
            summary = mc.get_summary()
            return (
                [row["action"] for row in summary["recommended_now"]],
                {row["action"]: row["reason"] for row in summary["hidden_now"]},
            )

        # --- The key a client sends back is the key the row was given.
        scanlon_key = "family-schedule:pay-scanlon-vocal-invoices-2752-2765-2775"
        assert answer_task_key("family-schedule", scanlon_key) == scanlon_key
        assert answer_task_key("mit-book", "449") == "mit-book:449"
        assert mc._memory_task_ref(scanlon_key) is None, "a key ending in digits is not a Memory task id"
        assert mc._memory_task_ref("byb:task/629") == "629"

        # --- Done on a Red item with no Memory task survives the next packet.
        scanlon = {"label": "Pay Scanlon vocal invoices 2752, 2765, 2775", "project": "family-schedule",
                   "detail": "$25 each, personal, not Xero", "evidence": "113467, 113531", "task_id": None}
        thurston = {"label": "Decide on Thurston Elementary science fair table", "project": "outreach",
                    "detail": "Fri Jan 29, 2027; not accepted, not calendared", "evidence": "113507", "task_id": None}
        book = {"label": "Email MIT Press for editor and deadline", "project": "mit-book",
                "detail": "Two pings already sent with no action from the press", "evidence": "113518", "task_id": None}
        memory.snapshot = red_packet([scanlon, thurston, book])
        actions, hidden = shown()
        assert actions == [scanlon["label"], thurston["label"], book["label"]], actions
        assert hidden == {}, hidden

        row = next(r for r in mc.get_summary()["recommended_now"] if r["action"] == scanlon["label"])
        assert row["task_key"] == scanlon_key, row
        result = mc.record_task_answer(
            item_id=row["task_key"], disposition="done", actor="Greg Gage", source="cortex-board",
            todo={"title": row["action"], "project": row["project"]},
        )
        assert result["task_key"] == scanlon_key, result
        done_capture = memory.captures[-1]
        assert done_capture["memory_visibility"] == "knowledge", done_capture
        assert "marked done via Cortex" in done_capture["raw_content"], done_capture
        assert result["disposition"]["metadata"]["evidence_watermark"] == done_capture["capture_id"], result

        actions, hidden = shown()
        assert scanlon["label"] not in actions, actions
        assert hidden[scanlon["label"]].startswith("done on "), hidden

        memory.snapshot = red_packet([dict(scanlon), thurston, book])  # the next true-up repeats it
        actions, hidden = shown()
        assert scanlon["label"] not in actions, "a repeated packet must not bring a done item back"

        # --- Evidence newer than the answer reopens it, and says why.
        memory.snapshot = red_packet([{**scanlon, "evidence": f"113467, {done_capture['capture_id'] + 50}"}, thurston, book])
        summary = mc.get_summary()
        reopened = next(r for r in summary["recommended_now"] if r["action"] == scanlon["label"])
        assert reopened["reason"].startswith("New evidence ("), reopened
        memory.snapshot = red_packet([scanlon, thurston, book])

        # --- A decision hides the question and becomes a task with an owner.
        result = mc.record_task_answer(
            item_id="outreach:decide-on-thurston-elementary-science-fair-table", disposition="answered",
            note="Answer: ask Jacob whether he wants to do it; he can be paid.", actor="Greg Gage", source="cortex-board",
            todo={"title": thurston["label"], "project": "outreach"},
        )
        follow_up = memory.tasks[result["follow_up_task"]["id"]]
        assert "Carry out Greg's decision" in follow_up["description"], follow_up
        assert "ask Jacob" in follow_up["description"], follow_up
        assert "Owner: watson" in follow_up["description"], follow_up
        assert mc.normalize_task(follow_up)["owner"] == "watson"
        assert not mc.owner_is_greg_action(mc.normalize_task(follow_up)["owner"]), "the follow-up is not Greg's to do"
        actions, hidden = shown()
        assert thurston["label"] not in actions, actions
        assert hidden[thurston["label"]].startswith("answered on "), hidden

        again = mc.record_task_answer(
            item_id="outreach:decide-on-thurston-elementary-science-fair-table", disposition="answered",
            note="Answer: ask Jacob whether he wants to do it; he can be paid.", actor="Greg Gage", source="cortex-board",
            todo={"title": thurston["label"], "project": "outreach"},
        )
        assert again["follow_up_task"]["id"] == result["follow_up_task"]["id"], "a retry must not open a second follow-up"

        # --- An answer already on record is applied from its own capture and date.
        captures_before = len(memory.captures)
        late = mc.record_task_answer(
            item_id="byb-api:exposed-internal-api-key", disposition="done", source="cortex-board",
            todo={"title": "Exposed internal API key", "project": "byb-api"},
            answer_capture_id=113827, answered_at="2026-11-20T20:10:00+00:00",
        )
        assert len(memory.captures) == captures_before, "no second capture for an answer already on record"
        assert late["disposition"]["metadata"]["evidence_watermark"] == 113827, late
        assert late["disposition"]["updated_at"] == "2026-11-20T20:10:00+00:00", late
        key_item = {"label": "Exposed internal API key", "project": "byb-api", "evidence": "113757, 113763", "task_id": None}
        memory.snapshot = red_packet([key_item])
        assert shown()[1] == {"Exposed internal API key": "done on 2026-11-20"}
        memory.snapshot = red_packet([{**key_item, "evidence": "113757, 113900"}])
        assert shown()[0] == ["Exposed internal API key"], "evidence after the original answer reopens it"
        memory.snapshot = red_packet([scanlon, thurston, book])

        # --- A comment leaves the item up and still gets an owner.
        result = mc.record_task_answer(
            item_id="mit-book:email-mit-press-for-editor-and-deadline", disposition="discuss",
            note="Who is my editor now?", actor="Greg Gage", source="cortex-board",
            todo={"title": book["label"], "project": "mit-book"},
        )
        assert result["disposition"] is None and result["follow_up_task"]["id"] in memory.tasks, result
        assert "Respond to Greg's comment" in memory.tasks[result["follow_up_task"]["id"]]["description"]
        actions, hidden = shown()
        assert actions == [book["label"]], actions  # detail saying "no action" no longer drops it

        # --- Snooze hides until the date, then the item returns.
        tomorrow = (mc._local_today() + timedelta(days=1)).isoformat()
        mc.record_task_answer(item_id="mit-book:email-mit-press-for-editor-and-deadline", disposition="snoozed",
                              snooze_until=tomorrow, source="cortex-board", todo={"title": book["label"], "project": "mit-book"})
        actions, hidden = shown()
        assert hidden.get(book["label"]) == f"snoozed until {tomorrow}", hidden
        mc.record_task_answer(item_id="mit-book:email-mit-press-for-editor-and-deadline", disposition="snoozed",
                              snooze_until=mc._local_today().isoformat(), source="cortex-board",
                              todo={"title": book["label"], "project": "mit-book"})
        actions, hidden = shown()
        assert book["label"] in actions, actions

        # --- Undo.
        mc.record_task_answer(item_id=scanlon_key, disposition="reopen", source="cortex-board",
                              todo={"title": scanlon["label"], "project": "family-schedule"})
        actions, hidden = shown()
        assert scanlon["label"] in actions, actions

        # --- A Red item tied to a Memory task follows that task, even once closed.
        memory.add_task(629, "NIMH: submit revised Abstract, Narrative and Aims", status="To Do")
        nimh = {"label": "Submit revised NIMH documents", "project": "nimh-grant", "task_id": 629, "evidence": "113300"}
        memory.snapshot = red_packet([nimh])
        assert shown()[0] == [nimh["label"]]
        mc.record_task_answer(item_id="629", disposition="done", source="cortex-board",
                              todo={"title": nimh["label"], "project": "nimh-grant"})
        assert memory.tasks[629]["status"] == "done", memory.tasks[629]
        actions, hidden = shown()
        assert actions != [nimh["label"]] and hidden[nimh["label"]] == "task 629 is done", (actions, hidden)
        memory.snapshot = red_packet([{**nimh, "evidence": f"113300, {memory.next_capture_id + 40}"}])
        summary = mc.get_summary()
        assert [row["action"] for row in summary["recommended_now"]] == [nimh["label"]], "new evidence outranks the closed task"
        assert summary["recommended_now"][0]["reason"].startswith("New evidence ("), summary["recommended_now"][0]
        assert summary["recommended_now"][0]["id"].endswith(":629"), summary["recommended_now"][0]
        memory.add_task(630, "Follow up with David Donley", status="Done")  # closed by another agent, no answer saved
        donley = {"label": "Follow up with David Donley", "project": "spikestation-r25", "task_id": "630"}
        memory.snapshot = red_packet([donley])
        actions, hidden = shown()
        assert hidden.get(donley["label"]) == "task 630 is done", (actions, hidden)

        # --- A row keeps its id when the row above it is answered and hidden.
        first = {"label": "Sign the lease", "project": "byb-ops", "evidence": "113001"}
        second = {"label": "Call the bank", "project": "byb-ops", "evidence": "113002"}
        memory.snapshot = red_packet([first, second])
        ids_before = {row["action"]: row["id"] for row in mc.get_summary()["recommended_now"]}
        mc.record_task_answer(item_id="byb-ops:sign-the-lease", disposition="done", source="cortex-board",
                              todo={"title": first["label"], "project": "byb-ops"})
        ids_after = {row["action"]: row["id"] for row in mc.get_summary()["recommended_now"]}
        assert ids_after == {second["label"]: ids_before[second["label"]]}, (ids_before, ids_after)
        assert ids_before[first["label"]] != ids_before[second["label"]]

        # --- The same wording in another project is a different item.
        etienne_book = {"label": "Reply to Etienne", "project": "nsta-curriculum", "evidence": "113010"}
        etienne_ops = {"label": "Reply to Etienne", "project": "byb-ops", "evidence": "113011"}
        memory.snapshot = red_packet([etienne_book, etienne_ops])
        mc.record_task_answer(item_id="nsta-curriculum:reply-to-etienne", disposition="done", source="cortex-board",
                              todo={"title": "Reply to Etienne", "project": "nsta-curriculum"})
        left = mc.get_summary()["recommended_now"]
        assert [(row["project"], row["action"]) for row in left] == [("byb-ops", "Reply to Etienne")], left

        # --- With a fresh packet, answering everything leaves Today empty. Task rows do not refill it.
        memory.add_task(638, "Email MIT Press for the editor", status="To Do")
        mc.record_task_answer(item_id="byb-ops:reply-to-etienne", disposition="done", source="cortex-board",
                              todo={"title": "Reply to Etienne", "project": "byb-ops"})
        summary = mc.get_summary()
        assert summary["recommended_now"] == [], summary["recommended_now"]
        assert summary["headline"]["title"].startswith("No Red Greg action"), summary["headline"]
        del memory.tasks[638]

        # --- A long label with a link still matches the key the row was given.
        long_item = {"label": "Review " + "the revised specific aims page and budget justification " * 2 + "before Friday",
                     "project": "nimh-grant", "action_url": "https://mail.google.com/mail/u/0/#inbox/abc", "evidence": "113020"}
        memory.snapshot = red_packet([long_item])
        long_row = mc.get_summary()["recommended_now"][0]
        assert not long_row["task_key"].endswith("-"), long_row["task_key"]
        mc.record_task_answer(item_id=long_row["task_key"], disposition="done", source="cortex-board",
                              todo={"title": long_row["action"], "project": long_row["project"]})
        assert mc.get_summary()["recommended_now"] == [], "Done on a long label must stick"

        # --- A task id written as "T820" is task 820 on both sides.
        memory.add_task(820, "Renew the IRB protocol", status="To Do")
        irb = {"label": "Renew the IRB protocol", "project": "urop", "task_id": "T820", "evidence": "113030"}
        memory.snapshot = red_packet([irb])
        irb_row = mc.get_summary()["recommended_now"][0]
        assert irb_row["task_key"] == "urop:820" and irb_row["id"].endswith(":820"), irb_row
        mc.record_task_answer(item_id="T820", disposition="done", source="cortex-board", todo={"title": irb["label"], "project": "urop"})
        assert memory.tasks[820]["status"] == "done"
        memory.down = {"/v1/tasks/820"}  # even if the task cannot be read, the saved answer hides it
        mc._closed_task_memo.clear()
        assert mc.get_summary()["recommended_now"] == []
        memory.down = set()

        # --- Only capture ids count as evidence, and what the item cited when answered never reopens it.
        assert mc._evidence_capture_ids({"evidence": "113040; INV-204518, #1054321, $250000, Memory 113564, capture:113565 (113566)."}) == [113040, 113564, 113565, 113566]
        assert mc._evidence_capture_ids({"evidence": [113698, "113678"]}) == [113698, 113678]
        assert mc._evidence_capture_ids({"evidence": None}) == []
        invoice = {"label": "Pay the framing invoice", "project": "byb-ops", "evidence": "113040; INV-204518, #1054321, $250000"}
        memory.snapshot = red_packet([invoice])
        mc.record_task_answer(item_id="byb-ops:pay-the-framing-invoice", disposition="done", source="cortex-board",
                              todo={"title": invoice["label"], "project": "byb-ops"})
        assert mc.get_summary()["recommended_now"] == [], "numbers that are not capture ids must not reopen an item"
        future_id = memory.next_capture_id + 500
        cited_early = {"label": "Approve the poster proof", "project": "sfn-2026", "evidence": f"113050, {future_id}"}
        memory.snapshot = red_packet([cited_early])
        mc.record_task_answer(item_id="sfn-2026:approve-the-poster-proof", disposition="done", source="cortex-board",
                              todo={"title": cited_early["label"], "project": "sfn-2026"})
        assert mc.get_summary()["recommended_now"] == [], "evidence the item already cited when answered is not new"

        # --- If the follow-up cannot be opened, nothing else changes, and the retry completes.
        memory.add_task(830, "Decide the booth size", status="To Do")
        booth = {"label": "Decide the booth size", "project": "sfn-2026", "task_id": 830, "evidence": "113060"}
        memory.snapshot = red_packet([booth])
        real_post = memory.post

        def failing_post(path, json, params=None, timeout=30):
            if path == "/v1/tasks":
                raise RuntimeError("Memory refused the new task")
            return real_post(path, json, params, timeout)

        mc._post = failing_post
        try:
            mc.record_task_answer(item_id="830", disposition="answered", note="Answer: 10x10.", source="cortex-board",
                                  todo={"title": booth["label"], "project": "sfn-2026"})
            raise AssertionError("a failed follow-up must fail the answer")
        except RuntimeError:
            pass
        assert memory.tasks[830]["status"] == "To Do", "the decision task must stay open when its follow-up was not created"
        assert [row["action"] for row in mc.get_summary()["recommended_now"]] == [booth["label"]]
        mc._post = memory.post
        retried = mc.record_task_answer(item_id="830", disposition="answered", note="Answer: 10x10.", source="cortex-board",
                                        todo={"title": booth["label"], "project": "sfn-2026"})
        assert memory.tasks[830]["status"] == "done" and retried["follow_up_task"]["id"] in memory.tasks

        # --- An undo that cannot reach Memory fails loudly instead of claiming success.
        memory.down = {"/v1/tasks/830"}
        try:
            mc.record_task_answer(item_id="830", disposition="reopen", source="cortex-board", todo={"title": booth["label"], "project": "sfn-2026"})
            raise AssertionError("reopen must not report success when Memory cannot be read")
        except RuntimeError:
            pass
        memory.down = set()
        mc.record_task_answer(item_id="830", disposition="reopen", source="cortex-board", todo={"title": booth["label"], "project": "sfn-2026"})
        assert memory.tasks[830]["status"] == "open"
        assert [row["action"] for row in mc.get_summary()["recommended_now"]] == [booth["label"]]

        # --- Undo reopens a Memory task that Done closed through a key match.
        memory.add_task(840, "Order the banner", status="To Do", partOf="byb:project/sfn-2026")
        banner = {"label": "Order the banner", "project": "sfn-2026", "evidence": "113070"}
        memory.snapshot = red_packet([banner])
        mc.record_task_answer(item_id="sfn-2026:order-the-banner", disposition="done", source="cortex-board",
                              todo={"title": banner["label"], "project": "sfn-2026"})
        assert memory.tasks[840]["status"] == "done", "Done on a label that names an open task closes that task"
        mc.record_task_answer(item_id="sfn-2026:order-the-banner", disposition="reopen", source="cortex-board",
                              todo={"title": banner["label"], "project": "sfn-2026"})
        assert memory.tasks[840]["status"] == "open", memory.tasks[840]
        assert [row["action"] for row in mc.get_summary()["recommended_now"]] == [banner["label"]]

        # --- Labels that say "no action" are left out, and reported.
        memory.snapshot = red_packet([{"label": "FYI: HHD wire is waiting on BofA", "project": "spikerbot-ks"}])
        actions, hidden = shown()
        assert hidden == {"FYI: HHD wire is waiting on BofA": "label reads as no action for Greg"}, (actions, hidden)

        # --- A choice reaches the page with its question and options.
        card = {"question": "What counts as a pass?", "options": ["21 of 30 (recommended)", "24 of 30"], "input": "singleChoice"}
        memory.snapshot = red_packet([{"label": "Choose the pass bar", "project": "byb-ops", "decision_card": card}, {"label": "Send the form", "project": "byb-ops"}])
        rows = mc.get_summary()["recommended_now"]
        assert rows[0]["decision_card"] == card and "decision_card" not in rows[1], rows

        # --- Nothing past the limit disappears without a trace.
        memory.snapshot = red_packet([{"label": f"Send report {n}", "project": "byb-ops"} for n in range(1, 8)])
        actions, hidden = shown()
        assert len(actions) == mc.MAX_TODAY_RECOMMENDATIONS, actions
        assert hidden == {"Send report 6": "over the Today limit of 5", "Send report 7": "over the Today limit of 5"}, hidden

        # --- Open tasks in the "To Do" vocabulary are no longer filtered out upstream.
        memory.tasks.clear()
        memory.task_queries.clear()
        memory.add_task(301, "Legacy row", status="open")
        memory.add_task(638, "Email MIT Press", status="To Do")
        memory.add_task(639, "Call Jeremy", status="In Progress")
        memory.add_task(640, "Old news", status="Done")
        open_ids = [task["id"] for task in mc.get_tasks(include_complete=False, limit=50)]
        assert open_ids == [639, 638, 301], open_ids
        assert all("status" not in query for query in memory.task_queries), memory.task_queries
        assert [task["id"] for task in mc.get_tasks(status="open", limit=50)] == [638, 301]

        # --- The fallback list skips rows that went stale long ago.
        memory.tasks.clear()
        long_ago = (mc._local_today() - timedelta(days=40)).isoformat()
        soon = (mc._local_today() + timedelta(days=1)).isoformat()
        memory.add_task(625, "Decide the product-page layout", status="To Do", due_date=long_ago, dueDate=long_ago)
        memory.add_task(638, "Email MIT Press for the editor", status="To Do", due_date=soon, dueDate=soon)
        memory.snapshot = None
        actions, hidden = shown()
        assert actions == ["Email MIT Press for the editor"], actions
        assert hidden == {"Decide the product-page layout": "more than 14 days past due; needs triage"}, hidden

        # --- A project is closed when Memory says so, not when its status mentions a word.
        memory.projects = {
            "spikerecorder": {"id": 7, "slug": "spikerecorder", "title": "SpikeRecorder", "priority": "High",
                              "status": "PR 529 merged; Microsoft canceled the old listing", "lifecycle_state": "active"},
            "urop": {"id": 8, "slug": "urop", "title": "UROP", "priority": "Medium",
                     "status": "IRB role disclosed to Luca", "lifecycle_state": "active"},
            "swarm": {"id": 13, "slug": "swarm", "title": "Swarm", "priority": "Low",
                      "status": "Still writing", "lifecycle_state": "closed"},
        }
        assert sorted(project["slug"] for project in mc.get_projects()) == ["spikerecorder", "urop"]
        assert sorted(project["slug"] for project in mc.get_projects(state="closed")) == ["swarm"]

    print("OK: answers on Today items stick, and nothing is hidden without a reason.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
