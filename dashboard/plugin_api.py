"""Relay between the Hermes desktop app and the control planes of agent-iap proxies.

Lists every proxy's pending approval questions and forwards answers to them. The
admin tokens stay in this process; the desktop half only sees questions and
token-free URLs.
"""

import asyncio
import json
import logging
import os
import tempfile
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

PROXIES_FILE = Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes")) / "plugin-data" / "agent-iap" / "proxies.toml"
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


class NewProxy(BaseModel):
    url: str
    admin_token: str


class ProxyUnreachable(Exception):
    pass


def parse_proxy_url(url: str) -> Proxy:
    """`http://:TOKEN@host:port` — the admin token rides in the URL's password."""
    parts = urllib.parse.urlsplit(url)
    return Proxy(
        name=f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}",
        admin_token=urllib.parse.unquote(parts.password or ""),
    )


def load_proxies(proxies_file: Path) -> list[Proxy]:
    if not proxies_file.exists():
        return []
    try:
        with proxies_file.open("rb") as file:
            urls = tomllib.load(file).get("urls", [])
    except tomllib.TOMLDecodeError as error:
        raise HTTPException(500, f"{proxies_file}: {error}") from error
    return [parse_proxy_url(url) for url in urls]


def build_proxy_url(proxy: Proxy) -> str:
    scheme, address = proxy.name.split("://", 1)
    return f"{scheme}://:{urllib.parse.quote(proxy.admin_token, safe='')}@{address}"


def save_proxies(proxies_file: Path, proxies: list[Proxy]) -> None:
    """Rewrite `proxies_file` atomically, readable only by its owner since it holds admin tokens."""
    # json.dumps output is a valid TOML basic string.
    lines = "".join(f"  {json.dumps(build_proxy_url(proxy))},\n" for proxy in proxies)
    proxies_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(dir=proxies_file.parent, prefix=".proxies-")
    try:
        with os.fdopen(descriptor, "w") as file:
            file.write(f"urls = [\n{lines}]\n")
        os.replace(temporary_name, proxies_file)
    except BaseException:
        os.unlink(temporary_name)
        raise


def parse_new_proxy(new_proxy: NewProxy) -> Proxy:
    parts = urllib.parse.urlsplit(new_proxy.url.strip())
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise HTTPException(422, f"{new_proxy.url} is not an http:// or https:// URL")
    if parts.username or parts.password:
        raise HTTPException(422, "put the admin token in its own field, not in the URL")
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        raise HTTPException(422, f"{new_proxy.url} has a path; give only scheme, host and port")
    try:
        parts.port
    except ValueError as error:
        raise HTTPException(422, f"{new_proxy.url} has an invalid port") from error
    if not new_proxy.admin_token:
        raise HTTPException(422, "the admin token is empty")
    return parse_proxy_url(f"{parts.scheme}://:{urllib.parse.quote(new_proxy.admin_token, safe='')}@{parts.netloc}")


def describe_proxies(proxies: list[Proxy]) -> dict:
    return {"proxies": [{"name": proxy.name} for proxy in proxies]}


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
        try:
            return error.code, json.loads(error.read() or b"{}")
        except json.JSONDecodeError as decode_error:
            raise ProxyUnreachable(f"answered {error.code} without JSON") from decode_error
    except (urllib.error.URLError, TimeoutError, ConnectionError) as error:
        logger.debug("agent-iap at %s: %s", proxy.name, error)
        raise ProxyUnreachable("not reachable") from error
    except json.JSONDecodeError as error:
        logger.debug("agent-iap at %s: %s", proxy.name, error)
        raise ProxyUnreachable("did not answer with JSON") from error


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

    @router.get("/proxies")
    async def list_proxies() -> dict:
        return describe_proxies(load_proxies(proxies_file))

    @router.post("/proxies")
    async def add_proxy(new_proxy: NewProxy) -> dict:
        added = parse_new_proxy(new_proxy)
        proxies = load_proxies(proxies_file)
        replaced = [added if proxy.name == added.name else proxy for proxy in proxies]
        if added not in replaced:
            replaced.append(added)
        save_proxies(proxies_file, replaced)
        return describe_proxies(replaced)

    @router.delete("/proxies")
    async def remove_proxy(name: str) -> dict:
        proxies = load_proxies(proxies_file)
        remaining = [proxy for proxy in proxies if proxy.name != name]
        if len(remaining) == len(proxies):
            raise HTTPException(404, f"no agent-iap at {name} in proxies.toml")
        save_proxies(proxies_file, remaining)
        return describe_proxies(remaining)

    return router


router = build_router(PROXIES_FILE)
