"""Relay between the Hermes desktop app and the control planes of agent-iap proxies.

Lists every proxy's pending approval questions and forwards answers to them. The
admin tokens stay in this process; the desktop half only sees questions and
token-free URLs.
"""

import asyncio
import json
import logging
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

logger = logging.getLogger(__name__)

PROXIES_FILE = Path(__file__).resolve().parent.parent / "proxies.toml"
REQUEST_TIMEOUT_SECS = 3


@dataclass(frozen=True)
class Proxy:
    """One agent-iap control plane. `name` is its URL without the admin token."""

    name: str
    admin_token: str


class Answer(BaseModel):
    proxy: str
    id: str
    verdict: Literal["allow", "deny"]
    remember: bool = False


class ProxyUnreachable(Exception):
    pass


def parse_proxy_url(url: str) -> Proxy:
    """`http://:TOKEN@host:port` — the admin token rides in the URL's password."""
    parts = urllib.parse.urlsplit(url)
    return Proxy(
        name=f"{parts.scheme}://{parts.hostname}:{parts.port}" if parts.port else f"{parts.scheme}://{parts.hostname}",
        admin_token=urllib.parse.unquote(parts.password or ""),
    )


def load_proxies(proxies_file: Path) -> list[Proxy]:
    with proxies_file.open("rb") as file:
        return [parse_proxy_url(url) for url in tomllib.load(file).get("urls", [])]


def call_control_plane(proxy: Proxy, method: str, path: str, body: dict | None = None) -> tuple[int, object]:
    """One request to a proxy's control plane, as (status, decoded JSON)."""
    request = urllib.request.Request(
        proxy.name + path,
        method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"authorization": f"Bearer {proxy.admin_token}", "content-type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECS) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read() or b"{}")
    except (urllib.error.URLError, TimeoutError, ConnectionError) as error:
        logger.debug("agent-iap at %s: %s", proxy.name, error)
        raise ProxyUnreachable("not reachable") from error


async def fetch_proxy_questions(proxy: Proxy) -> dict:
    try:
        status, questions = await asyncio.to_thread(call_control_plane, proxy, "GET", "/pending")
    except ProxyUnreachable as error:
        return {"name": proxy.name, "error": str(error), "questions": []}
    if status != 200:
        return {"name": proxy.name, "error": f"answered {status}: {questions}", "questions": []}
    return {"name": proxy.name, "error": None, "questions": questions}


def build_router(proxies_file: Path) -> APIRouter:
    router = APIRouter()

    @router.get("/pending")
    async def list_pending_questions() -> dict:
        proxies = load_proxies(proxies_file)
        return {"proxies": list(await asyncio.gather(*(fetch_proxy_questions(proxy) for proxy in proxies)))}

    @router.post("/decide")
    async def forward_answer(answer: Answer) -> object:
        proxies = load_proxies(proxies_file)
        proxy = next((proxy for proxy in proxies if proxy.name == answer.proxy), None)
        if proxy is None:
            configured = ", ".join(proxy.name for proxy in proxies)
            raise HTTPException(404, f"no agent-iap at {answer.proxy} in proxies.toml; configured: {configured}")
        body = {"id": answer.id, "verdict": answer.verdict, "remember": answer.remember}
        try:
            status, reply = await asyncio.to_thread(call_control_plane, proxy, "POST", "/decide", body)
        except ProxyUnreachable as error:
            raise HTTPException(502, f"{proxy.name}: {error}") from error
        if status != 200:
            raise HTTPException(status, reply.get("error", reply) if isinstance(reply, dict) else reply)
        return reply

    return router


router = build_router(PROXIES_FILE)
