"""Heartbeat service - periodic agent wake-up to check for tasks."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Coroutine

from loguru import logger

from nanobot.heartbeat.checks import CheckTracker, run_checks

if TYPE_CHECKING:
    from nanobot.providers.base import LLMProvider

_HEARTBEAT_TOOL = [
    {
        "type": "function",
        "function": {
            "name": "heartbeat",
            "description": "Report heartbeat decision after reviewing tasks.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["skip", "run"],
                        "description": "skip = nothing to do, run = has active tasks",
                    },
                    "tasks": {
                        "type": "string",
                        "description": "Natural-language summary of active tasks (required for run)",
                    },
                },
                "required": ["action"],
            },
        },
    }
]


_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_COMPLETED_RE = re.compile(r"^#{1,6}\s*completed\b", re.IGNORECASE | re.MULTILINE)


def has_active_tasks(content: str) -> bool:
    """Return True if HEARTBEAT.md holds anything beyond headings, comments and
    the "Completed" section.

    Lets the heartbeat skip the LLM call entirely when there is nothing to
    decide, which matters on a small CPU-only machine running a local model.
    """
    text = _COMMENT_RE.sub("", content)
    match = _COMPLETED_RE.search(text)
    if match:
        text = text[: match.start()]
    for line in text.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            return True
    return False


class HeartbeatService:
    """
    Periodic heartbeat service that wakes the agent to check for tasks.

    Phase 1 (decision): reads HEARTBEAT.md and asks the LLM — via a virtual
    tool call — whether there are active tasks.  This avoids free-text parsing
    and the unreliable HEARTBEAT_OK token.

    Phase 2 (execution): only triggered when Phase 1 returns ``run``.  The
    ``on_execute`` callback runs the task through the full agent loop and
    returns the result to deliver.
    """

    def __init__(
        self,
        workspace: Path,
        provider: LLMProvider,
        model: str,
        on_execute: Callable[[str], Coroutine[Any, Any, str]] | None = None,
        on_notify: Callable[[str], Coroutine[Any, Any, None]] | None = None,
        interval_s: int = 30 * 60,
        enabled: bool = True,
        checks: list[Any] | None = None,
        check_interval_s: int = 5 * 60,
        on_alert: Callable[[str], Coroutine[Any, Any, None]] | None = None,
        on_tick: Callable[[], None] | None = None,
    ):
        self.workspace = workspace
        self.provider = provider
        self.model = model
        self.on_execute = on_execute
        self.on_notify = on_notify
        self.interval_s = interval_s
        self.enabled = enabled
        self.checks = list(checks or [])
        self.check_interval_s = check_interval_s
        self.on_alert = on_alert
        self.on_tick = on_tick
        self._tracker = CheckTracker(self.checks)
        self._running = False
        self._task: asyncio.Task | None = None
        self._check_task: asyncio.Task | None = None

    @property
    def heartbeat_file(self) -> Path:
        return self.workspace / "HEARTBEAT.md"

    def _read_heartbeat_file(self) -> str | None:
        if self.heartbeat_file.exists():
            try:
                return self.heartbeat_file.read_text(encoding="utf-8")
            except Exception:
                return None
        return None

    async def _decide(self, content: str) -> tuple[str, str]:
        """Phase 1: ask LLM to decide skip/run via virtual tool call.

        Returns (action, tasks) where action is 'skip' or 'run'.
        """
        response = await self.provider.chat(
            messages=[
                {"role": "system", "content": "You are a heartbeat agent. Call the heartbeat tool to report your decision."},
                {"role": "user", "content": (
                    "Review the following HEARTBEAT.md and decide whether there are active tasks.\n\n"
                    f"{content}"
                )},
            ],
            tools=_HEARTBEAT_TOOL,
            model=self.model,
        )

        if not response.has_tool_calls:
            return "skip", ""

        args = response.tool_calls[0].arguments
        return args.get("action", "skip"), args.get("tasks", "")

    async def start(self) -> None:
        """Start the heartbeat service."""
        if not self.enabled:
            logger.info("Heartbeat disabled")
            return
        if self._running:
            logger.warning("Heartbeat already running")
            return

        self._running = True
        self._task = asyncio.create_task(self._run_loop())
        if self.checks:
            self._check_task = asyncio.create_task(self._check_loop())
        logger.info(
            "Heartbeat started (every {}s, {} deterministic checks every {}s)",
            self.interval_s, len(self.checks), self.check_interval_s,
        )

    def stop(self) -> None:
        """Stop the heartbeat service."""
        self._running = False
        if self._task:
            self._task.cancel()
            self._task = None
        if self._check_task:
            self._check_task.cancel()
            self._check_task = None

    async def _check_loop(self) -> None:
        """Run deterministic checks on their own, shorter interval (no LLM)."""
        while self._running:
            try:
                await self.run_checks_once()
                await asyncio.sleep(self.check_interval_s)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("Heartbeat check loop error: {}", e)
                await asyncio.sleep(self.check_interval_s)

    async def run_checks_once(self) -> list[str]:
        """Run all checks once and deliver any resulting alerts. Returns the alert messages."""
        results = await run_checks(self.checks)
        for r in results:
            logger.debug("Heartbeat check {}: {} ({})", r.name, "ok" if r.ok else "FAIL", r.message)
        messages = self._tracker.evaluate(results)
        for m in messages:
            logger.warning("Heartbeat alert: {}", m)
            if self.on_alert:
                await self.on_alert(m)
        return messages

    async def _run_loop(self) -> None:
        """Main heartbeat loop."""
        while self._running:
            try:
                await asyncio.sleep(self.interval_s)
                if self._running:
                    await self._tick()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("Heartbeat error: {}", e)

    async def _tick(self) -> None:
        """Execute a single heartbeat tick."""
        if self.on_tick:
            self.on_tick()
        content = self._read_heartbeat_file()
        if not content:
            logger.debug("Heartbeat: HEARTBEAT.md missing or empty")
            return
        if not has_active_tasks(content):
            logger.debug("Heartbeat: no active tasks in HEARTBEAT.md, skipping LLM call")
            return

        logger.info("Heartbeat: checking for tasks...")

        try:
            action, tasks = await self._decide(content)

            if action != "run":
                logger.info("Heartbeat: OK (nothing to report)")
                return

            logger.info("Heartbeat: tasks found, executing...")
            if self.on_execute:
                response = await self.on_execute(tasks)
                if response and self.on_notify:
                    logger.info("Heartbeat: completed, delivering response")
                    await self.on_notify(response)
        except Exception:
            logger.exception("Heartbeat execution failed")

    async def trigger_now(self) -> str | None:
        """Manually trigger a heartbeat."""
        content = self._read_heartbeat_file()
        if not content:
            return None
        action, tasks = await self._decide(content)
        if action != "run" or not self.on_execute:
            return None
        return await self.on_execute(tasks)
