"""Deterministic heartbeat checks.

Cheap, scriptable health checks that run on a timer with no LLM involved.
Results go through :class:`CheckTracker`, which turns raw pass/fail results
into notifications only on state changes (first sustained failure, periodic
reminders while still failing, and recovery) so a flapping or long-lived
failure doesn't spam the user's chat.

Check types (``HeartbeatCheckConfig.type``):

* ``disk_free`` — ``path`` must have at least ``min_gb`` GiB free.
* ``port``      — TCP connect to ``host``:``port`` must succeed.
* ``http``      — GET ``url`` must return 2xx/3xx (and contain ``contains``
                  in the body if given).
* ``command``   — run ``command`` (argv list, no shell); exit 0 = ok.
                  The first line of output becomes the message.
"""

from __future__ import annotations

import asyncio
import shutil
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from nanobot.config.schema import HeartbeatCheckConfig


@dataclass
class CheckResult:
    name: str
    ok: bool
    message: str


def _first_line(text: str, limit: int = 200) -> str:
    for line in text.splitlines():
        line = line.strip()
        if line:
            return line[:limit]
    return ""


async def _check_disk_free(spec: "HeartbeatCheckConfig") -> CheckResult:
    usage = await asyncio.to_thread(shutil.disk_usage, spec.path)
    free_gb = usage.free / 1024**3
    ok = free_gb >= spec.min_gb
    return CheckResult(spec.name, ok, f"{free_gb:.1f} GiB free on {spec.path} (min {spec.min_gb:g})")


async def _check_port(spec: "HeartbeatCheckConfig") -> CheckResult:
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(spec.host, spec.port), timeout=spec.timeout_s
        )
    except (OSError, asyncio.TimeoutError) as e:
        return CheckResult(spec.name, False, f"{spec.host}:{spec.port} unreachable ({type(e).__name__})")
    writer.close()
    try:
        await writer.wait_closed()
    except OSError:
        pass
    return CheckResult(spec.name, True, f"{spec.host}:{spec.port} reachable")


def _http_get(url: str, timeout: float) -> tuple[int, str]:
    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read(65536).decode("utf-8", errors="replace")


async def _check_http(spec: "HeartbeatCheckConfig") -> CheckResult:
    try:
        status, body = await asyncio.to_thread(_http_get, spec.url, spec.timeout_s)
    except urllib.error.HTTPError as e:
        return CheckResult(spec.name, False, f"{spec.url} -> HTTP {e.code}")
    except (urllib.error.URLError, OSError, TimeoutError) as e:
        return CheckResult(spec.name, False, f"{spec.url} unreachable ({type(e).__name__})")
    if not (200 <= status < 400):
        return CheckResult(spec.name, False, f"{spec.url} -> HTTP {status}")
    if spec.contains and spec.contains not in body:
        return CheckResult(spec.name, False, f"{spec.url} response missing {spec.contains!r}")
    return CheckResult(spec.name, True, f"{spec.url} -> HTTP {status}")


async def _check_command(spec: "HeartbeatCheckConfig") -> CheckResult:
    if not spec.command:
        return CheckResult(spec.name, False, "no command configured")
    try:
        proc = await asyncio.create_subprocess_exec(
            *spec.command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
    except OSError as e:
        return CheckResult(spec.name, False, f"could not start {spec.command[0]}: {e}")
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=spec.timeout_s)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return CheckResult(spec.name, False, f"timed out after {spec.timeout_s:g}s")
    text = _first_line(out.decode("utf-8", errors="replace"))
    ok = proc.returncode == 0
    return CheckResult(spec.name, ok, text or f"exit {proc.returncode}")


_RUNNERS = {
    "disk_free": _check_disk_free,
    "port": _check_port,
    "http": _check_http,
    "command": _check_command,
}


async def run_check(spec: "HeartbeatCheckConfig") -> CheckResult:
    """Run one check; never raises."""
    runner = _RUNNERS.get(spec.type)
    if runner is None:
        return CheckResult(spec.name, False, f"unknown check type {spec.type!r}")
    try:
        return await runner(spec)
    except Exception as e:  # a broken check must not kill the loop
        return CheckResult(spec.name, False, f"check error: {type(e).__name__}: {e}")


async def run_checks(specs: list["HeartbeatCheckConfig"]) -> list[CheckResult]:
    return list(await asyncio.gather(*(run_check(s) for s in specs)))


@dataclass
class _State:
    consecutive_failures: int = 0
    alerted: bool = False
    last_alert_at: float = 0.0
    failing_since: float = 0.0


class CheckTracker:
    """Turns raw check results into user-facing messages on state changes."""

    def __init__(self, specs: list["HeartbeatCheckConfig"]):
        self._specs = {s.name: s for s in specs}
        self._state: dict[str, _State] = {s.name: _State() for s in specs}

    def evaluate(self, results: list[CheckResult], now: float | None = None) -> list[str]:
        now = time.time() if now is None else now
        messages: list[str] = []
        for r in results:
            spec = self._specs.get(r.name)
            st = self._state.setdefault(r.name, _State())
            if r.ok:
                if st.alerted:
                    down_min = max(1, int((now - st.failing_since) / 60))
                    messages.append(f"✅ {r.name} recovered after ~{down_min} min — {r.message}")
                st.consecutive_failures = 0
                st.alerted = False
                continue

            if st.consecutive_failures == 0:
                st.failing_since = now
            st.consecutive_failures += 1
            threshold = spec.fail_threshold if spec else 2
            renotify = spec.renotify_s if spec else 6 * 3600
            if st.consecutive_failures < threshold:
                continue
            if not st.alerted:
                st.alerted = True
                st.last_alert_at = now
                messages.append(f"⚠️ {r.name} failing — {r.message}")
            elif renotify > 0 and now - st.last_alert_at >= renotify:
                st.last_alert_at = now
                hours = (now - st.failing_since) / 3600
                messages.append(f"⚠️ {r.name} still failing ({hours:.1f}h) — {r.message}")
        return messages
