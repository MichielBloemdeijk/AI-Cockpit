"""The one way Jarvis calls OpenAI's Responses API.

A refused call is waited out and repeated when OpenAI says it was only a
temporary limit (429) or a server error; every failure is logged with OpenAI's
own error details. What still fails becomes a `ModelServiceError` whose
`describe()` says in plain words what went wrong, so the conversation can tell
the owner instead of hiding it.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import logging
from typing import Any

import httpx

from app.config import settings

log = logging.getLogger(__name__)

RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
MAX_ATTEMPTS = 3
MAX_WAIT_SECONDS = 20.0  # waited between attempts, in total
MAX_SINGLE_WAIT_SECONDS = 10.0


class ModelServiceError(RuntimeError):
    """OpenAI refused or failed a call, after any retries."""

    def __init__(self, *, status: int | None, error_type: str | None, code: str | None, message: str,
                 attempts: int, waited: float) -> None:
        self.status, self.error_type, self.code = status, error_type, code
        self.message, self.attempts, self.waited = message, attempts, waited
        super().__init__(self.describe())

    @property
    def transient(self) -> bool:
        return self.status in RETRY_STATUSES and self.code != "insufficient_quota"

    def describe(self) -> str:
        if self.code == "insufficient_quota":
            cause = "the OpenAI account has run out of credit"
        elif self.status == 429:
            cause = "OpenAI is rate-limiting Jarvis's thinking model"
        elif self.status is None:
            cause = "OpenAI could not be reached"
        elif self.status >= 500:
            cause = "OpenAI's service returned an error"
        else:
            cause = "OpenAI rejected the request"
        details = ", ".join(str(part) for part in (
            f"HTTP {self.status}" if self.status else self.error_type, self.code) if part)
        tries = f"{self.attempts} attempt{'s' if self.attempts != 1 else ''}"
        if self.waited:
            tries += f" over {self.waited:.0f} s"
        message = f": {self.message[:200]}" if self.message else ""
        return f"{cause} ({details}; {tries}){message}"


def describe_failure(error: BaseException) -> str:
    """One plain sentence for why handling a request stopped."""
    if isinstance(error, ModelServiceError):
        return error.describe()
    if isinstance(error, TimeoutError):
        return "a Jarvis tool did not answer within its time limit"
    return f"Jarvis hit an internal error ({type(error).__name__}: {str(error)[:200]})"


def _error_body(response: httpx.Response) -> dict[str, Any]:
    try:
        error = response.json().get("error")
    except (ValueError, AttributeError):
        return {}
    return error if isinstance(error, dict) else {}


def _retry_delay(response: httpx.Response, attempt: int) -> float:
    headers = response.headers
    try:
        if "retry-after-ms" in headers:
            delay = float(headers["retry-after-ms"]) / 1000
        elif "retry-after" in headers:
            delay = float(headers["retry-after"])
        else:
            delay = float(2 ** attempt)
    except ValueError:
        delay = float(2 ** attempt)
    return min(max(delay, 0.5), MAX_SINGLE_WAIT_SECONDS)


async def create_response(payload: dict[str, Any], *, purpose: str, client: httpx.AsyncClient | None = None,
                          timeout: float = 60,
                          sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep) -> dict[str, Any]:
    """POST /responses; return the parsed response or raise `ModelServiceError`."""
    url = settings.openai_live_base_url.rstrip("/") + "/responses"
    headers = {"Authorization": "Bearer " + settings.openai_api_key}
    owned = client is None
    http = client or httpx.AsyncClient(timeout=timeout, trust_env=False)
    waited = 0.0
    try:
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                response = await http.post(url, headers=headers, json=payload, timeout=timeout)
            except httpx.TransportError as exc:
                # It may have reached OpenAI and run: repeating it could pay twice.
                log.warning("OpenAI Responses call for %s failed: %s: %s", purpose, type(exc).__name__, exc)
                raise ModelServiceError(status=None, error_type=type(exc).__name__, code=None,
                                        message=str(exc), attempts=attempt, waited=waited) from exc
            if not response.is_error:
                return response.json()
            error = _error_body(response)
            failure = ModelServiceError(status=response.status_code, error_type=error.get("type"),
                code=error.get("code"), message=str(error.get("message") or response.reason_phrase or ""),
                attempts=attempt, waited=waited)
            delay = _retry_delay(response, attempt)
            log.warning("OpenAI Responses call for %s failed (attempt %s): HTTP %s %s %s: %s", purpose, attempt,
                        response.status_code, failure.error_type, failure.code, failure.message[:300])
            if not failure.transient or attempt == MAX_ATTEMPTS or waited + delay > MAX_WAIT_SECONDS:
                raise failure
            await sleep(delay)
            waited += delay
        raise AssertionError("unreachable")
    finally:
        if owned:
            await http.aclose()


__all__ = ["ModelServiceError", "create_response", "describe_failure"]
