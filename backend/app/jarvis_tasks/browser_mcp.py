"""A worker's web browser: Playwright's MCP server behind Jarvis's rules (plan 18, workstream 5).

The harness starts this next to the task MCP server. It runs the pinned
official Playwright MCP server on Jarvis's own Chrome profile and forwards a
curated set of its tools. Before an action it reads the page and:

- hands passwords, payments and purchases to the owner (never done by a worker);
- asks the owner first before a submit that changes something outside (send,
  book, post, delete), with "Always for this site" as an answer;
- keeps uploads out of credential stores.

The page check is a heuristic on the accessibility snapshot; the worker's
instructions say the same, so a missed rule is still a rule the worker knows.
"""
from __future__ import annotations

import argparse
import asyncio
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import sys
from typing import Any
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
for _value in sys.argv:
    if _value.startswith("--home="):
        os.environ["AI_COCKPIT_HOME"] = _value.removeprefix("--home=")

from app.db.session import close_engine, initialize_engine, session_scope  # noqa: E402
from app.services.tasks.service import task_service  # noqa: E402

PLAYWRIGHT_MCP = "@playwright/mcp@0.0.84"
EXPOSED = ("browser_navigate", "browser_navigate_back", "browser_snapshot", "browser_find", "browser_click",
           "browser_type", "browser_fill_form", "browser_select_option", "browser_press_key", "browser_hover",
           "browser_wait_for", "browser_take_screenshot", "browser_tabs", "browser_handle_dialog",
           "browser_file_upload", "browser_close")
# A click on one of these changes something outside: asked first.
SUBMIT = re.compile(r"\b(send|submit|book|reserve|order|post|publish|delete|remove|confirm|apply|register|sign ?up|"
                    r"subscribe|cancel (my|the|order|booking|subscription)|unsubscribe|share|invite|"
                    r"verstuur|verzend|bevestig|boek|bestel|verwijder|plaats|aanmelden)\b",
                    re.IGNORECASE)
# Money and new-account terms are the owner's alone, whatever the site.
OWNER_ONLY = re.compile(r"\b(buy|pay|purchase|checkout|check out|place (my )?order|complete (the )?(order|purchase)|"
                        r"donate|transfer|betaal|afrekenen|koop|doneer|overboeken)\b", re.IGNORECASE)
SECRET_FIELD = re.compile(r"password|wachtwoord|passcode|\bpin\b|card ?number|cvc|cvv|security code|iban|"
                          r"kaartnummer|one-time code|verification code", re.IGNORECASE)
SEARCH_FIELD = re.compile(r"\b(search|zoek)", re.IGNORECASE)
CAPTCHA = re.compile(r"captcha|not a robot|geen robot", re.IGNORECASE)
ALWAYS = "Always for this site"


def parse_page(text: str) -> tuple[str, dict[str, str]]:
    """The page URL and each element reference's snapshot line."""
    url = next((match.group(1) for match in re.finditer(r"- Page URL: (\S+)", text)), "")
    refs = {match.group(2): match.group(1).strip() for match in re.finditer(r"^\s*- (.*?)\[ref=(e\d+)\]", text, re.M)}
    return url, refs


def element(arguments: dict[str, Any], refs: dict[str, str]) -> str:
    target = str(arguments.get("target") or "")
    return f"{refs.get(target, '')} {arguments.get('element') or ''}".strip()


def classify(name: str, arguments: dict[str, Any], refs: dict[str, str], last_typed: str) -> tuple[str, str]:
    """('owner' | 'ask' | 'ok', what) for one tool call."""
    if name == "browser_type":
        line = element(arguments, refs)
        if SECRET_FIELD.search(line):
            return "owner", f"typing into {line or 'a secret field'}"
        if arguments.get("submit") and not SEARCH_FIELD.search(line):
            return "ask", f"submit {line or 'the form'}"
    if name == "browser_fill_form":
        for field in arguments.get("fields") or []:
            line = f"{element(field, refs)} {field.get('name') or ''}"
            if SECRET_FIELD.search(line):
                return "owner", f"filling {line.strip()}"
    if name == "browser_press_key" and str(arguments.get("key")) == "Enter" and not SEARCH_FIELD.search(last_typed):
        return "ask", f"submit {last_typed or 'the form'} with Enter"
    if name == "browser_click":
        line = element(arguments, refs)
        if OWNER_ONLY.search(line):
            return "owner", f"clicking {line}"
        role = line.split(" ", 1)[0].casefold() if line else ""
        if role in {"button", "link", "menuitem", ""} and SUBMIT.search(line):
            return "ask", f"click {line}"
    return "ok", ""


class Browser:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.child: asyncio.subprocess.Process | None = None
        self.next_id = 1000
        self.last_typed = ""
        self.fence = dict(attempt_id=args.attempt_id, execution_run_id=args.run_id, claim_token=args.claim_token)

    async def start(self) -> None:
        npx = shutil.which("npx.cmd") or shutil.which("npx") or "npx"
        profile = Path(self.args.profile).resolve()
        profile.mkdir(parents=True, exist_ok=True)
        output = Path(self.args.workspace) / ".browser"
        output.mkdir(parents=True, exist_ok=True)
        command = [npx, "-y", PLAYWRIGHT_MCP, "--browser", "chrome", "--user-data-dir", str(profile),
                   "--output-dir", str(output), "--file-paths", "absolute", "--block-service-workers"]
        if not self.args.headed:
            command.append("--headless")
        self.child = await asyncio.create_subprocess_exec(
            *command, cwd=self.args.workspace, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, limit=64 * 1024 * 1024)
        await self.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                          "clientInfo": {"name": "jarvis-browser", "version": "1"}})
        await self.notify("notifications/initialized")

    async def notify(self, method: str) -> None:
        assert self.child and self.child.stdin
        self.child.stdin.write((json.dumps({"jsonrpc": "2.0", "method": method}) + "\n").encode())
        await self.child.stdin.drain()

    async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        assert self.child and self.child.stdin and self.child.stdout
        self.next_id += 1
        ident = self.next_id
        self.child.stdin.write((json.dumps({"jsonrpc": "2.0", "id": ident, "method": method, "params": params})
                                + "\n").encode())
        await self.child.stdin.drain()
        while True:
            line = await self.child.stdout.readline()
            if not line:
                raise RuntimeError("The browser stopped")
            message = json.loads(line)
            if message.get("id") == ident:
                if "error" in message:
                    raise RuntimeError(str(message["error"].get("message") or message["error"]))
                return message["result"]

    async def tools(self) -> list[dict[str, Any]]:
        if self.child is None:
            await self.start()  # Chrome starts with the first use, not with the worker
        listed = (await self.request("tools/list", {}))["tools"]
        return [tool for tool in listed if tool["name"] in EXPOSED]

    async def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if name not in EXPOSED:
            return text_result(f"{name} is not available to workers", error=True)
        if self.child is None:
            await self.start()
        if name == "browser_navigate" and urlparse(str(arguments.get("url"))).scheme not in {"http", "https"}:
            return text_result("Only http and https pages; read local files with your file tools.", error=True)
        if name == "browser_file_upload":
            from app.services.tasks.worker_access import denied
            refused = [reason for path in arguments.get("paths") or [] if (reason := denied(Path(str(path))))]
            if refused:
                return text_result(refused[0], error=True)
        if name in {"browser_type", "browser_fill_form", "browser_press_key", "browser_click"}:
            snapshot = await self.request("tools/call", {"name": "browser_snapshot", "arguments": {}})
            url, refs = parse_page(result_text(snapshot))
            verdict, what = classify(name, arguments, refs, self.last_typed)
            if name == "browser_type":
                self.last_typed = element(arguments, refs)
            if verdict == "owner":
                return text_result(
                    f"Not done: {what} is for the owner alone (passwords, codes, payment details, purchases and "
                    "new-account terms). Ask the owner with task_question to do this step: they sign in or finish "
                    "it in Jarvis's browser on the computer (jarvis.ps1 Browser), then continue.", error=True)
            if verdict == "ask" and (waiting := await self.permission(url, what)) is not None:
                return waiting
        result = await self.request("tools/call", {"name": name, "arguments": arguments})
        if CAPTCHA.search(result_text(result)):
            result.setdefault("content", []).append({"type": "text", "text": (
                "This page shows a CAPTCHA. Never solve it: ask the owner with task_question to do it in "
                "Jarvis's browser (jarvis.ps1 Browser), or find another way.")})
        return result

    async def permission(self, url: str, what: str) -> dict[str, Any] | None:
        """None when this submit may go ahead; otherwise the question the run waits on."""
        from sqlalchemy import select

        from app.db.tables import BrowserSite, TaskQuestion

        site = (urlparse(url).hostname or "").casefold()
        async with session_scope() as session:
            if site and await session.get(BrowserSite, site) is not None:
                return None
            rows = (await session.execute(select(TaskQuestion).where(
                TaskQuestion.task_id == self.args.task_id, TaskQuestion.asking_run_id == self.args.run_id,
                TaskQuestion.permission_json.is_not(None)))).scalars().all()
        page = urlparse(url)
        digest = sha256(json.dumps([site, page.path, what]).encode()).hexdigest()
        permission = {"kind": "browser_submit", "site": site, "action_digest": digest,
                      "arguments": {"site": site, "page": f"{page.scheme}://{page.netloc}{page.path}", "action": what}}
        asked = [row for row in rows if row.permission_json == permission]
        if asked and asked[-1].state == "answered":
            answer = (asked[-1].answer or "").casefold()
            if answer == ALWAYS.casefold():
                await allow_site(site)
                return None
            if answer == "approve":
                return None
            return text_result("The owner said no to this; don't do it another way.", error=True)
        if asked:
            return text_result(json.dumps({"status": "waiting_for_input", "question_id": asked[-1].id}))
        question = await task_service.ask_question(self.args.task_id,
            question=f"On {site}: {what}?", permission=permission,
            idempotency_key=f"browser-permission:{self.args.run_id}:{digest[:32]}", **self.fence)
        return text_result(json.dumps({
            "status": "waiting_for_input", "question_id": question.id,
            "next": ("The owner is asked to approve this submit. Stop tools; the run continues after the answer, "
                     "in a new browser session: redo the steps up to it, then submit again.")}))

    async def close(self) -> None:
        """npx starts Node, which starts Chrome: the whole tree goes, not only the wrapper."""
        if self.child is None or self.child.returncode is not None:
            return
        if os.name == "nt":
            import subprocess
            await asyncio.to_thread(subprocess.run, ["taskkill", "/T", "/F", "/PID", str(self.child.pid)],
                                    capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            self.child.kill()
        try:
            await asyncio.wait_for(self.child.wait(), 10)
        except TimeoutError:
            pass


async def allow_site(site: str) -> None:
    from app.db.tables import BrowserSite
    async with session_scope() as session:
        if await session.get(BrowserSite, site) is None:
            session.add(BrowserSite(site=site))


def result_text(result: dict[str, Any]) -> str:
    return "\n".join(str(part.get("text") or "") for part in result.get("content") or [] if isinstance(part, dict))


def text_result(text: str, *, error: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": error}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    for name in ("--database-url", "--task-id", "--run-id", "--attempt-id", "--claim-token", "--workspace", "--profile"):
        parser.add_argument(name, required=True)
    parser.add_argument("--home", default="")
    parser.add_argument("--headed", action="store_true")
    return parser


async def _handle(message: dict[str, Any], browser: Browser) -> dict[str, Any] | None:
    method, ident = message.get("method"), message.get("id")
    if ident is None:
        return None
    if method == "initialize":
        result: dict[str, Any] = {"protocolVersion": (message.get("params") or {}).get("protocolVersion", "2025-06-18"),
                                  "capabilities": {"tools": {}}, "serverInfo": {"name": "jarvis_browser", "version": "1"}}
    elif method == "tools/list":
        result = {"tools": await browser.tools()}
    elif method == "tools/call":
        params = message.get("params") or {}
        try:
            result = await browser.call(str(params.get("name")), dict(params.get("arguments") or {}))
        except Exception as exc:  # noqa: BLE001 - the worker needs the reason
            result = text_result(f"{type(exc).__name__}: {exc}"[:800], error=True)
    elif method == "ping":
        result = {}
    else:
        return {"jsonrpc": "2.0", "id": ident, "error": {"code": -32601, "message": "Method not found"}}
    return {"jsonrpc": "2.0", "id": ident, "result": result}


async def _main() -> None:
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    args = _parser().parse_args()
    initialize_engine(args.database_url)
    browser = Browser(args)
    try:
        while True:
            line = await asyncio.to_thread(sys.stdin.readline)
            if not line:
                return
            response = await _handle(json.loads(line), browser)
            if response is not None:
                sys.stdout.write(json.dumps(response, ensure_ascii=True, separators=(",", ":")) + "\n")
                sys.stdout.flush()
    finally:
        await browser.close()
        await close_engine()


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    asyncio.run(_main())
