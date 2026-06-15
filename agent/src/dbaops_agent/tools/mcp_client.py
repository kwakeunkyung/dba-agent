"""MCP client → 로컬 stdio MCP 서버 멀티플렉서.

기존 AgentCore Gateway(HTTP JSON-RPC + Cognito) 트랜스포트를 대체한다. 에이전트가
실행되는 컨테이너 안에서 mcp_servers.SERVERS 의 stdio MCP 서버들을 직접 spawn 하고,
도구 호출을 해당 세션으로 라우팅한다.

공개 API(`list_tools()` / `call()`)와 도구 이름 규약(`<server>___<tool>`)은 기존과
동일하게 유지하므로 mcp_auto / mcp_tools 는 수정 없이 동작한다.

구현 메모 — anyio cancel-scope 제약:
  stdio_client / ClientSession 의 async-context enter·exit 는 같은 task 에서 일어나야
  한다. 그래서 서버마다 전용 워커 코루틴(`_server_worker`)이 컨텍스트 수명을 통째로
  소유하고 stop 이벤트까지 대기한다. 호출(call_tool/list_tools)은 저장된 session 객체의
  메서드를 다른 task 에서 호출하는 것이라 안전하다.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import threading
from contextlib import suppress
from typing import Any

from mcp import ClientSession
from mcp.client.stdio import stdio_client

from .mcp_servers import enabled_servers

logger = logging.getLogger(__name__)


def _cache_key(tool: str, params: dict[str, Any]) -> str:
    payload = json.dumps(params, sort_keys=True, default=str)
    return f"{tool}:{hashlib.sha1(payload.encode()).hexdigest()}"


# ───────────────────────── 백그라운드 이벤트 루프 ─────────────────────────


class _LoopThread:
    """모든 MCP 세션이 살아가는 단일 백그라운드 asyncio 루프."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run, name="mcp-loop", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def run(self, coro, timeout: float | None):
        fut = asyncio.run_coroutine_threadsafe(coro, self.loop)
        return fut.result(timeout)


_LOOP = _LoopThread()


# ───────────────────────── 서버 워커 ─────────────────────────


async def _server_worker(spec, holder: dict, ready: asyncio.Event, stop: asyncio.Event) -> None:
    """한 MCP 서버의 stdio 컨텍스트 수명을 통째로 소유하는 task.

    enter/exit 가 같은 task 안에서 일어나도록 보장한다. session 을 holder 에 넣고
    stop 이벤트까지 대기 → 호출 측은 holder['session'] 으로 메서드를 호출한다.
    """
    try:
        params = spec.build()
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                listed = await session.list_tools()
                holder["session"] = session
                holder["tools"] = listed.tools
                holder["ok"] = True
                ready.set()
                await stop.wait()
    except Exception as e:  # noqa: BLE001
        holder["error"] = e
        logger.warning("MCP server %s failed to start: %s", spec.name, e)
        ready.set()


class MCPClient:
    """로컬 stdio MCP 서버 멀티플렉서. (기존 Gateway 클라이언트와 동일 인터페이스)"""

    def __init__(self, endpoint: str | None = None, timeout: float = 120.0, max_retries: int = 2) -> None:
        # endpoint 인자는 하위호환용으로만 받고 무시한다.
        self.timeout = timeout
        self.max_retries = max_retries
        self._lock = threading.Lock()
        self._ready = False
        self._holders: dict[str, dict] = {}   # server_name -> {session, tools, ok, error}
        self._stop: asyncio.Event | None = None

    # ── 초기화 ──

    def _ensure(self) -> None:
        with self._lock:
            if self._ready:
                return
            _LOOP.run(self._setup(), timeout=self.timeout)
            self._ready = True

    async def _setup(self) -> None:
        self._stop = asyncio.Event()
        specs = enabled_servers()
        readies: list[tuple[Any, dict, asyncio.Event]] = []
        for spec in specs:
            holder: dict = {}
            ready = asyncio.Event()
            self._holders[spec.name] = holder
            asyncio.create_task(_server_worker(spec, holder, ready, self._stop))
            readies.append((spec, holder, ready))
        # 모든 서버가 ready(성공/실패) 될 때까지 대기
        for _spec, _holder, ready in readies:
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(ready.wait(), timeout=self.timeout)
        ok = [n for n, h in self._holders.items() if h.get("ok")]
        logger.info("MCP local: %d/%d servers up: %s", len(ok), len(specs), ok)

    def _session(self, server: str):
        holder = self._holders.get(server)
        if not holder or not holder.get("ok"):
            raise RuntimeError(f"MCP server '{server}' not available")
        return holder["session"]

    # ── tools/list ──

    def list_tools(self, *, max_pages: int = 20) -> list[dict[str, Any]]:
        """기동된 모든 서버의 도구를 `<server>___<tool>` prefix 로 합쳐 반환."""
        self._ensure()
        out: list[dict[str, Any]] = []
        for server, holder in self._holders.items():
            if not holder.get("ok"):
                continue
            for t in holder.get("tools", []):
                out.append({
                    "name":        f"{server}___{t.name}",
                    "description": t.description or "",
                    "inputSchema": t.inputSchema or {"type": "object"},
                })
        if not out:
            logger.warning("no MCP tools available — agent will run with no tools")
        else:
            logger.info("MCP local: collected %d tools", len(out))
        return out

    # ── tools/call ──

    def call(
        self,
        tool: str,
        params: dict[str, Any],
        *,
        cache: dict[str, Any] | None = None,
        budget: list[int] | None = None,
    ) -> Any:
        self._ensure()
        if cache is not None:
            key = _cache_key(tool, params)
            if key in cache:
                logger.debug("cache hit %s", key)
                return cache[key]
        if budget is not None:
            import os
            if budget[0] <= 0 and os.environ.get("DBAOPS_IGNORE_BUDGET", "").lower() not in ("1", "true", "yes"):
                raise RuntimeError(f"tool_budget exhausted on {tool}")
            budget[0] -= 1

        result = self._invoke(tool, params)

        if cache is not None:
            cache[_cache_key(tool, params)] = result
        return result

    def _split(self, tool: str) -> tuple[str, str]:
        if "___" in tool:
            server, name = tool.split("___", 1)
            return server, name
        # prefix 없으면 단일 도구 이름이 유일한 서버에 매칭되는 경우는 없으므로 그대로.
        return tool, tool

    def _invoke(self, tool: str, params: dict[str, Any]) -> Any:
        server, name = self._split(tool)
        last_err: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                session = self._session(server)
                res = _LOOP.run(session.call_tool(name, params or {}), timeout=self.timeout)
                return _unwrap_result(res)
            except Exception as e:  # noqa: BLE001
                last_err = e
                wait = 0.5 * (2 ** attempt)
                logger.warning("MCP call %s attempt %d failed: %s (retry in %.1fs)", tool, attempt + 1, e, wait)
                if attempt < self.max_retries:
                    import time
                    time.sleep(wait)
        raise RuntimeError(f"MCP call {tool} failed after {self.max_retries + 1} attempts: {last_err}")


def _unwrap_result(res: Any) -> Any:
    """CallToolResult → 기존 Gateway 와 동일하게 content[0].text 의 JSON 을 파싱해 반환."""
    if getattr(res, "isError", False):
        # content 에 에러 메시지가 들어옴
        msg = _first_text(res) or "tool error"
        raise RuntimeError(f"MCP tool error: {msg}")
    text = _first_text(res)
    if text is not None:
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return {"raw": text}
    sc = getattr(res, "structuredContent", None)
    if isinstance(sc, dict):
        # FastMCP 가 비-dict 반환을 {"result": ...} 로 감싸는 경우 풀어준다.
        if set(sc.keys()) == {"result"}:
            return sc["result"]
        return sc
    return {}


def _first_text(res: Any) -> str | None:
    content = getattr(res, "content", None) or []
    for block in content:
        text = getattr(block, "text", None)
        if isinstance(text, str):
            return text
    return None
