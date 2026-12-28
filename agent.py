import asyncio
import uuid
from typing import Any
import sys
from pathlib import Path
from logging.handlers import RotatingFileHandler
import httpx
from mcp.client.streamable_http import streamable_http_client
import json
from mcp import ClientSession
import logging
from tools import CORE_TOOLS
from RAG import rag, TOOLS
from mcp.shared.exceptions import MCPError
from agent_workflow import run_workflow, AgentHistory
from config import PYCHARM_MCP_URL, MAX_ACTIVE_DISCOVERED
from acp import (
    PROTOCOL_VERSION,
    Agent,
    InitializeResponse,
    LoadSessionResponse,
    NewSessionResponse,
    PromptResponse,
    SetSessionModeResponse,
    run_agent,
    update_agent_message_text,
)
from acp.interfaces import Client
from acp.schema import (
    ClientCapabilities,
    HttpMcpServer,
    Implementation,
    McpServerStdio,
    SseMcpServer,
    AgentCapabilities, PromptCapabilities, McpCapabilities, SessionCapabilities,
    AgentAuthCapabilities, LogoutCapabilities, SessionDeleteCapabilities, AcpMcpServer,
    TextContentBlock, ImageContentBlock, AudioContentBlock, ResourceContentBlock
)
from prompt_metrics import PromptMetrics

PROJECT_ROOT = Path(__file__).resolve().parent
ERROR_LOG_PATH = PROJECT_ROOT / "agent_errors.log"


def setup_logging() -> None:
    """Log to stderr as before, and write ERROR+ records to a file in the project root."""
    logging.basicConfig(level=logging.INFO)

    file_handler = RotatingFileHandler(
        ERROR_LOG_PATH,
        maxBytes=2_000_000,
        backupCount=3,
        encoding="utf-8",
        delay=True,
    )
    file_handler.setLevel(logging.ERROR)
    file_handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    )
    logging.getLogger().addHandler(file_handler)

    def _excepthook(exc_type, exc, tb):
        logging.getLogger().critical("Uncaught exception", exc_info=(exc_type, exc, tb))
        sys.__excepthook__(exc_type, exc, tb)

    sys.excepthook = _excepthook


def acp_to_langchain_blocks(acp_prompt: list) -> list[dict]:
    """Convert ACP ContentBlocks into LangChain multimodal content blocks."""
    lc_blocks = []

    for block in acp_prompt:
        if isinstance(block, TextContentBlock):
            text = getattr(block, "text", None)
            type = getattr(block, "type", None)
            field_meta = getattr(block, "field_meta", None)
            lc_blocks.append({
                "type": type,
                "text": text,
                "extras": field_meta
            })

        elif isinstance(block, ImageContentBlock):
            data = getattr(block, "data", None)
            mime_type = getattr(block, "mimeType", None)
            type = getattr(block, "type", None)
            uri = getattr(block, "uri", None)
            field_meta = getattr(block, "field_meta", None)
            lc_blocks.append({
                "type": type,
                "base64": data,
                "mime_type": mime_type,
                "uri": uri,
                "extras": field_meta
            })

        elif isinstance(block, AudioContentBlock):
            data = getattr(block, "data", None)
            mime_type = getattr(block, "mimeType", None)
            lc_blocks.append({
                "type": "audio",
                "base64": data,
                "mime_type": mime_type,
            })

        # The pycharm acp client treats file as TextContentBlock, hence, this block is pretty useless until a future update of jetbrains
        elif isinstance(block, ResourceContentBlock):
            resource = getattr(block, "resource", None)
            uri = getattr(resource, "uri", None)
            mime_type = getattr(resource, "mimeType", None)
            text_content = getattr(resource, "text", None)
            blob_content = getattr(resource, "blob", None)

            if text_content is not None:
                lc_blocks.append({
                    "type": "text",
                    "text": f"[Resource URI: {uri}]\n{text_content}",
                })
            elif blob_content is not None:
                lc_blocks.append({
                    "type": "image" if mime_type.startswith("image/") else "file",
                    "base64": blob_content,
                    "mime_type": mime_type,
                    "uri": uri,
                })

    return lc_blocks


class NoesisAgent(Agent):
    """Manage agent sessions, MCP connections, tool discovery, and workflow execution."""
    _conn: Client

    def __init__(self) -> None:
        """Initialize the LLM client, MCP state, RAG system, and session history."""
        self._sessions: set[str] = set()
        self._mcp: ClientSession | None = None
        self._ollama_tools: list[dict[str, Any]] = []
        self._mcp_ready = asyncio.Event()
        self._mcp_stop = asyncio.Event()
        self._mcp_task: asyncio.Task | None = None
        self._mcp_error: BaseException | Exception | None = None
        self._rag = rag()
        self._discovered: dict[str, dict[str, dict]] = {}
        self._mcp_cfg: HttpMcpServer | None = None
        self.context_size = 0
        self.session_history: dict[str, AgentHistory] = {}

    async def _run_mcp(self) -> None:
        """Establish the MCP connection, initialize tools, and wait for shutdown."""
        try:
            cfg = self._mcp_cfg
            if cfg is not None:
                url = cfg.url
                headers = {h.name: h.value for h in (cfg.headers or [])}
            else:
                url = PYCHARM_MCP_URL
                headers = {}


            logging.info("Connecting to MCP at %s (header names: %s)", url, list(headers))

            async with httpx.AsyncClient(headers=headers, timeout=30.0) as http_client:
                async with streamable_http_client(url, http_client=http_client) as streams:
                    async with ClientSession(streams[0], streams[1]) as mcp:
                        await asyncio.wait_for(mcp.initialize(), timeout=15)
                        self._ollama_tools = list(CORE_TOOLS)
                        self._mcp = mcp
                        self._mcp_ready.set()
                        await self._mcp_stop.wait()
        except BaseException as exc:
            leaf = exc
            while isinstance(leaf, BaseExceptionGroup) and leaf.exceptions:
                leaf = leaf.exceptions[0]
            logging.error("MCP connection failed: %r", leaf, exc_info=True)
            self._mcp_error = leaf if isinstance(leaf, Exception) else exc
            if isinstance(exc, asyncio.CancelledError):
                raise
        finally:
            self._mcp = None
            self._mcp_ready.set()


    async def _reset_mcp(self) -> None:
        """Stop any running MCP task so the next _get_mcp() reconnects with fresh config."""
        if self._mcp_task and not self._mcp_task.done():
            self._mcp_stop.set()
            try:
                await self._mcp_task
            except BaseException:
                pass
        self._mcp_task = None

    async def _apply_mcp_servers(self, mcp_servers) -> None:
        for s in mcp_servers or []:
            if isinstance(s, HttpMcpServer):
                old = self._mcp_cfg
                changed = (
                    old is None
                    or old.url != s.url
                    or [(h.name, h.value) for h in (old.headers or [])]
                    != [(h.name, h.value) for h in (s.headers or [])]
                )
                self._mcp_cfg = s
                logging.info("MCP server from client: name=%s url=%s", s.name, s.url)
                if changed:
                    await self._reset_mcp()
                return
        logging.warning("No HttpMcpServer received from client; keeping existing/fallback config")

    def _active_tools(self, session_id: str) -> list[dict]:
        return self._ollama_tools + list(self._discovered.get(session_id, {}).values())

    async def _get_mcp(self) -> ClientSession:
        """Start the MCP connection if necessary and return the active session."""
        if self._mcp_task is None or self._mcp_task.done():
            # Reset state so a failed attempt can be retried
            self._mcp_ready.clear()
            self._mcp_stop.clear()
            self._mcp_error = None
            self._mcp_task = asyncio.create_task(self._run_mcp())
        await self._mcp_ready.wait()
        if self._mcp is None:
            err = self._mcp_error
            self._mcp_task = None
            raise RuntimeError(f"MCP unavailable: {err!r}")
        return self._mcp


    async def close(self) -> None:
        """Signal the MCP connection to stop and wait for its task to finish."""
        self._mcp_stop.set()
        if self._mcp_task:
            await self._mcp_task


    def on_connect(self, conn: Client) -> None:
        """Store the ACP client connection used to send session updates."""
        self._conn = conn


    async def initialize(self, protocol_version: int, client_capabilities: ClientCapabilities | None = None, client_info: Implementation | None = None, **kwargs: Any) -> InitializeResponse:
        """Negotiate protocol capabilities and return the agent's metadata."""
        agent_capabilities = AgentCapabilities(
            load_session=True,
            prompt_capabilities=PromptCapabilities(
                image=True,
                audio=True,
                embeddedContext=True,
                _meta=None
            ),
            mcp_capabilities=McpCapabilities(
                http=True,
                _meta=None
            ),
            auth=AgentAuthCapabilities(
                logout=LogoutCapabilities(_meta=None),
                _meta=None
            ),
            session_capabilities=SessionCapabilities(
                delete=SessionDeleteCapabilities(_meta=None),
                additionalDirectories=None,
                _meta=None
            ),
            position_encoding=None,
            field_meta=None
        )
        return InitializeResponse(
            protocolVersion=PROTOCOL_VERSION,
            agent_capabilities=agent_capabilities,
            agentInfo=Implementation(
                name="Noesis",
                title="example",
                version="0.1.0",
                _meta=None
            ),
            authMethods=None,
            _meta=None
        )

    async def new_session(
            self,
            cwd: str,
            additional_directories: list[str] | None = None,
            mcp_servers: list[HttpMcpServer | SseMcpServer | McpServerStdio | AcpMcpServer] | None = None,
            **kwargs: Any,
    ) -> NewSessionResponse:
        """Create a session with a globally unique ID and configure the requested HTTP MCP server."""
        logging.info("Received new session request")
        session_id = uuid.uuid4().hex
        self._sessions.add(session_id)
        self.session_history.setdefault(session_id, AgentHistory())

        await self._apply_mcp_servers(mcp_servers)

        return NewSessionResponse(sessionId=session_id, configOptions=None, _meta=None)


    async def load_session(
            self,
            cwd: str,
            session_id: str,
            mcp_servers: list[HttpMcpServer | SseMcpServer | McpServerStdio | AcpMcpServer] | None = None,
            additional_directories: list[str] | None = None,
            **kwargs: Any,
    ) -> LoadSessionResponse | None:
        """Register an existing session so it can continue processing requests."""
        logging.info("Received load session request %s", session_id)
        self.session_history.setdefault(session_id, AgentHistory())
        await self._apply_mcp_servers(mcp_servers)
        return LoadSessionResponse(_meta=None, configOptions=None)


    async def set_session_mode(self, session_id: str, mode_id: str, **kwargs: Any) -> SetSessionModeResponse | None:
        """Handle a session mode change notification."""
        logging.info("Received set session mode request %s -> %s", session_id, mode_id)
        return SetSessionModeResponse(_meta=None)

    async def _call_tool(self, session_id: str, name: str, args: dict[str, Any]) -> str:
        """Execute a RAG or MCP tool and return its result."""
        discovered = self._discovered.setdefault(session_id, {})

        try:
            if name == "search_memory":
                hits = await asyncio.to_thread(self._rag.search_memory, **args)
                if args.get("collection") == TOOLS:
                    for h in hits:
                        discovered[h["id"]] = {
                            "type": "function",
                            "function": {
                                "name": h["id"],
                                "description": h.get("description") or h["text"],
                                "parameters": h["input_schema"],
                            },
                        }
                    while len(discovered) > MAX_ACTIVE_DISCOVERED:
                        discovered.pop(next(iter(discovered)))
                    return json.dumps({"tools_now_available": [h["id"] for h in hits]})
                return json.dumps(hits, ensure_ascii=False)

            if name == "add_to_collection":
                return await asyncio.to_thread(self._rag.add_to_collection, **args)
            if name == "update_collection":
                return await asyncio.to_thread(self._rag.update_collection, **args)

            if name in discovered and self._mcp:
                try:
                    result = await self._mcp.call_tool(name, args)
                except MCPError as e:
                    logging.error("MCP error for %s: code=%s message=%s data=%s", name, e.code, e.message, e.data)
                    return f"MCP error calling {name}: {e.message} (code {e.code}). Check the tool's schema and your arguments."

                if result.structured_content is not None:
                    out = json.dumps(result.structured_content, ensure_ascii=False)
                else:
                    out = "\n".join(getattr(b, "text", "") for b in result.content)
                return f"Tool error: {out}" if result.is_error else out

            return f"Error: unknown tool '{name}'. Use search_memory(collection='tools') to find it."
        except Exception as e:
            logging.exception("tool %s failed (args=%s)", name, args)
            return f"Error calling {name}: {e}"

    async def prompt(self, session_id: str, prompt: Any, **kwargs: Any) -> PromptResponse:
        self._sessions.add(session_id)

        prompt = acp_to_langchain_blocks(prompt)

        metrics = PromptMetrics(session_id=session_id, prompt=prompt)

        workflow_started = False

        try:
            await self._get_mcp()

            workflow_started = True

            await run_workflow(
                prompt,
                self._send,
                session_id,
                self._call_tool,
                self._active_tools,
                self.session_history,
                metrics=metrics,
            )

        except BaseException as exc:
            metrics.error = f"{type(exc).__name__}: {exc}"

            if not workflow_started:
                try:
                    metrics.save()

                except Exception:
                    logging.exception("Failed to save prompt metrics")

            if not isinstance(exc, Exception):
                raise

            logging.exception("Prompt failed for session %s", session_id)

            await self._send(session_id, update_agent_message_text(str(exc)))

        return PromptResponse(stop_reason="end_turn", usage=None, field_meta=None)


    async def cancel(self, session_id: str, **kwargs: Any) -> None:
        """Handle a cancellation notification for the specified session."""
        logging.info("Received cancel notification for session %s", session_id)


    async def ext_method(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """Handle an extension method call and return a placeholder response."""
        logging.info("Received extension method call: %s", method)
        return {}


    async def ext_notification(self, method: str, params: dict[str, Any]) -> None:
        """Handle an extension notification."""
        logging.info("Received extension notification: %s", method)


    async def _send(self, session_id: str, update: Any) -> None:
        """Send an agent update to the connected ACP client."""
        await self._conn.session_update(session_id, update)


async def main() -> None:
    """Configure logging, run the agent, and clean up its resources."""
    setup_logging()
    agent = NoesisAgent()

    try:
        await run_agent(agent)
    finally:
        await agent.close()


if __name__ == "__main__":
    asyncio.run(main())