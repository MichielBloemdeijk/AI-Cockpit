"""Plan 18, workstream 5: a worker's browser asks first before a submit and never handles secrets or money."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from app.db.session import session_scope
from app.db.tables import BrowserSite
from app.jarvis_tasks.browser_mcp import Browser, classify, parse_page
from app.services.tasks.service import task_service
from app.services.tasks.worker_coordinator import worker_coordinator
from app.services.updates.notifications import quick_answers

PAGE = """### Page
- Page URL: https://booking.example.org/tables/new
### Snapshot
```yaml
- textbox "Your name" [ref=e3]
- textbox "Password" [ref=e4]
- searchbox "Search restaurants" [ref=e5]
- button "Book this table" [ref=e6] [cursor=pointer]
- button "Pay now" [ref=e7]
- link "Opening hours" [ref=e8]
- button "Accept all cookies" [ref=e9]
```"""


def test_the_page_check_tells_owner_steps_and_submits_from_ordinary_ones():
    url, refs = parse_page(PAGE)
    assert url == "https://booking.example.org/tables/new" and refs["e6"].startswith('button "Book this table"')
    assert classify("browser_click", {"target": "e8"}, refs, "")[0] == "ok"
    assert classify("browser_click", {"target": "e9"}, refs, "")[0] == "ok"  # a cookie banner isn't a submit
    assert classify("browser_click", {"target": "e6"}, refs, "") == ("ask", 'click button "Book this table"')
    assert classify("browser_click", {"target": "e7"}, refs, "")[0] == "owner"
    assert classify("browser_type", {"target": "e4", "text": "x"}, refs, "")[0] == "owner"
    assert classify("browser_type", {"target": "e3", "text": "Sander"}, refs, "")[0] == "ok"
    assert classify("browser_type", {"target": "e5", "text": "pizza", "submit": True}, refs, "")[0] == "ok"
    assert classify("browser_type", {"target": "e3", "text": "Sander", "submit": True}, refs, "")[0] == "ask"
    assert classify("browser_fill_form", {"fields": [{"target": "e4", "name": "pw", "type": "textbox", "value": "x"}]},
                    refs, "")[0] == "owner"
    assert classify("browser_press_key", {"key": "Enter"}, refs, refs["e5"])[0] == "ok"
    assert classify("browser_press_key", {"key": "Enter"}, refs, refs["e3"])[0] == "ask"


class FakePlaywright(Browser):
    """The Playwright server stands in: it serves PAGE and records the actions that reached it."""

    def __init__(self, args):
        super().__init__(args)
        self.child = object()
        self.done: list[str] = []

    async def request(self, method, params):
        if params.get("name") == "browser_snapshot":
            return {"content": [{"type": "text", "text": PAGE}]}
        self.done.append(params["name"])
        return {"content": [{"type": "text", "text": "done"}]}


async def claimed(key: str):
    created = await task_service.dispatch(goal="Book a table", origin_surface="test", idempotency_key=key)
    worker = await worker_coordinator.activate(process_identity=key)
    claim = (await worker_coordinator.claim_next(worker.worker_id)).task
    return SimpleNamespace(task_id=created.task.id, run_id=claim.execution_run_id, attempt_id=claim.attempt_id,
                           claim_token=claim.claim_token, workspace=claim.workspace_path, headed=False), worker


async def resumed(args, worker, question_id: str, answer: str):
    await worker_coordinator.release_claim(worker.worker_id, args.attempt_id)
    await task_service.answer_question(args.task_id, question_id, answer=answer, idempotency_key=answer)
    claim = (await worker_coordinator.claim_next(worker.worker_id)).task
    args.attempt_id, args.claim_token = claim.attempt_id, claim.claim_token
    return FakePlaywright(args)


@pytest.mark.asyncio
async def test_a_submit_waits_for_approval_and_always_allows_the_site():
    args, worker = await claimed("browser-submit")
    browser = FakePlaywright(args)
    waiting = json.loads((await browser.call("browser_click", {"target": "e6"}))["content"][0]["text"])
    assert waiting["status"] == "waiting_for_input" and browser.done == []
    question = (await task_service.get_task(args.task_id)).questions[0]
    assert "booking.example.org" in question.question
    assert quick_answers(question) == ["Approve", "Deny", "Always for this site"]

    browser = await resumed(args, worker, waiting["question_id"], "Always for this site")
    assert (await browser.call("browser_click", {"target": "e6"}))["content"][0]["text"] == "done"
    async with session_scope() as session:
        assert await session.get(BrowserSite, "booking.example.org") is not None
    # Another submit on that site no longer asks.
    assert (await browser.call("browser_type", {"target": "e3", "text": "Sander", "submit": True})).get("isError") is not True
    assert browser.done == ["browser_click", "browser_type"]


@pytest.mark.asyncio
async def test_a_denied_submit_and_owner_steps_never_reach_the_page():
    args, worker = await claimed("browser-deny")
    browser = FakePlaywright(args)
    refused = await browser.call("browser_click", {"target": "e7"})
    assert refused["isError"] and "for the owner alone" in refused["content"][0]["text"]
    assert (await browser.call("browser_navigate", {"url": "file:///C:/Users/x/.ssh/id_rsa"}))["isError"]
    assert (await browser.call("browser_evaluate", {"function": "() => 1"}))["isError"]
    waiting = json.loads((await browser.call("browser_click", {"target": "e6"}))["content"][0]["text"])
    browser = await resumed(args, worker, waiting["question_id"], "Deny")
    assert "said no" in (await browser.call("browser_click", {"target": "e6"}))["content"][0]["text"]
    assert browser.done == []


@pytest.mark.asyncio
async def test_an_ordinary_question_cant_be_answered_always():
    args, _ = await claimed("browser-plain")
    question = await task_service.ask_question(args.task_id, question="Approve this mail?", idempotency_key="q",
        permission={"kind": "app_call", "arguments": {}}, attempt_id=args.attempt_id,
        execution_run_id=args.run_id, claim_token=args.claim_token)
    with pytest.raises(ValueError, match="approve or deny"):
        await task_service.answer_question(args.task_id, question.id, answer="Always for this site",
                                           idempotency_key="always")
