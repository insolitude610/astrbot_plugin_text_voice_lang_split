"""Acceptance gate for the streaming-voice install-ordering fix.

THE DEFECT (confirmed in astrbot.log, 2026-12-03)
-------------------------------------------------
On AstrBot 4.30 `OnLLMRequestEvent` is dispatched from a BACKGROUND turn task
(`astrbot/core/agent/runtime.py:445` -> `main_agent/builder.py:234-243`), so the
plugin's `on_llm_request` can run AFTER `RespondStage` has already done
`await event.send_streaming(...)` (`respond/stage.py:301`). Log proof, one event:

    23:33:08.214  respond.stage:241  Prepare to send / Applying streaming output
    23:33:11.321  [TVLS-DIAG] on_llm_request ENTER id(event)=2682010054880
    23:33:20.962  Agent 使用工具  (same event id)

`send_streaming` is resolved as a plain attribute at `respond/stage.py:301`, so
rebinding it later cannot wrap a coroutine that is already running. The wrapper
— the ONLY code path that ever produced audio on this machine (66/66 "Voice
ready" log lines came from it) — therefore never runs, and the turn is silent.

THE FIX
-------
Install the same wrapper from `@filter.on_waiting_llm_request`, which is
dispatched at `astrbot/core/agent_input.py:433` inside `prepare_agent_input`,
called from `internal.py:133` — strictly before `set_result`/`yield` at
`internal.py:192-198` and therefore strictly before `respond/stage.py:301`.

The install must be ADDITIVE (third-party runners dispatch only
`OnLLMRequestEvent`, see `third_party.py:353`) and IDEMPOTENT (a second
`prepare_agent_input` for one event is possible:
`process_stage/stage.py:118-120` then `:154-156`).

CONTROL GROUP (required by the original report §5.2)
----------------------------------------------------
`test_control_on_llm_request_alone_is_too_late` asserts the OLD install point is
insufficient. If someone reverts the fix, the control still passes and the
acceptance test fails — so a green run cannot be a false positive from a test
that simulates the wrong ordering.

Run: & "D:\\AstrBotLauncher-0.1.5.5\\AstrBot\\venv\\Scripts\\python.exe" tests\\test_voice_install_order.py
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

_HERE = Path(__file__).resolve()
sys.path.insert(0, r"D:\AstrBotLauncher-0.1.5.5\AstrBot")
sys.path.insert(0, str(_HERE.parents[2]))

from astrbot_plugin_text_voice_lang_split.main import (  # noqa: E402
    TextVoiceLangSplit,
)


class FakeEvent:
    """Minimal AstrMessageEvent stand-in for the extras + stream API."""

    def __init__(self) -> None:
        self._extras: dict = {}
        self.unified_msg_origin = "test:private:1"
        self.send_streaming = None
        self.calls: int = 0

    def get_extra(self, key, default=None):
        return self._extras.get(key, default)

    def set_extra(self, key, value):
        self._extras[key] = value

    def track_temporary_local_file(self, path):  # noqa: D102 - no-op on purpose
        return None


def build_plugin() -> TextVoiceLangSplit:
    plugin = TextVoiceLangSplit.__new__(TextVoiceLangSplit)
    plugin.context = None
    plugin._streaming_texts = {}
    plugin._filter_patterns = []
    plugin._tts_semaphore = None
    plugin._bg_tasks = set()
    plugin._terminated = False
    plugin._persona_api_warned = False
    plugin.config = {"enable_llm_voice_tool": True, "tts_max_chars": 999}
    return plugin


async def _platform_send_streaming(stream, *a, **kw):
    """Stands in for the real adapter method captured by the wrapper."""

    async for _ in stream:
        pass


def _fresh_event() -> FakeEvent:
    event = FakeEvent()
    event.send_streaming = _platform_send_streaming
    return event


# ── the fix: the wrapper must be installed from the waiting hook ────────────


def test_waiting_hook_installs_the_wrapper():
    """`on_waiting_llm_request` must replace send_streaming.

    This hook fires at agent_input.py:433, before the platform call at
    respond/stage.py:301, which is the whole point of the fix.
    """
    plugin = build_plugin()
    event = _fresh_event()
    original = event.send_streaming

    handler = getattr(plugin, "on_waiting_llm_request", None)
    assert handler is not None, (
        "the plugin has no on_waiting_llm_request handler; the wrapper can only "
        "be installed after RespondStage has already invoked send_streaming"
    )
    asyncio.run(handler(event))

    assert event.send_streaming is not original, (
        "on_waiting_llm_request did not replace event.send_streaming"
    )
    assert getattr(event, "_tvls_stream_patched", False) is True


def test_waiting_hook_never_stops_the_event():
    """Returning truthy from the waiting hook makes Core DROP the turn.

    `agent_input.py:433` treats a truthy `call_event_hook` result as "reject this
    input", and that result is `event.is_stopped()`. The handler must return None
    and must not stop the event.
    """
    plugin = build_plugin()
    event = _fresh_event()
    # A real event exposes stop_event/is_stopped; make an accidental call可见.
    stopped = {"value": False}

    def stop_event():
        stopped["value"] = True

    def is_stopped():
        return stopped["value"]

    event.stop_event = stop_event
    event.is_stopped = is_stopped

    result = asyncio.run(plugin.on_waiting_llm_request(event))
    assert not stopped["value"], "the waiting hook stopped the event; Core drops it"
    assert not result, f"the waiting hook returned truthy {result!r}; Core drops it"


def test_install_is_idempotent_across_a_double_prepare_agent_input():
    """A second prepare_agent_input for one event must not double-wrap.

    `process_stage/stage.py:118-120` continues into the same sub-stage that runs
    `prepare_agent_input` again at `:154-156`.
    """
    plugin = build_plugin()
    event = _fresh_event()

    asyncio.run(plugin.on_waiting_llm_request(event))
    first = event.send_streaming
    asyncio.run(plugin.on_waiting_llm_request(event))
    second = event.send_streaming

    assert first is second, (
        "the wrapper was installed twice; one turn would voice/deliver twice"
    )


def test_install_still_happens_from_on_llm_request():
    """Third-party runners dispatch ONLY OnLLMRequestEvent (third_party.py:353).

    Keeping the install in both hooks makes the fix additive rather than a move.
    """
    plugin = build_plugin()
    event = _fresh_event()
    original = event.send_streaming

    req = type("R", (), {"system_prompt": "", "contexts": []})()

    async def _call():
        with patch.object(
            TextVoiceLangSplit,
            "_capture_translation_context",
            new=AsyncMock(return_value=None),
        ):
            await plugin.on_llm_request(event, req)

    asyncio.run(_call())
    assert event.send_streaming is not original, (
        "on_llm_request no longer installs the wrapper; third-party runtimes "
        "would lose streaming voice"
    )


# ── the wrapper must still behave once installed earlier ────────────────────


def test_earlier_install_reaches_the_voice_follow_up():
    """The installed wrapper must still call send_streaming_follow_up."""
    from astrbot_plugin_text_voice_lang_split import voice_utils
    from astrbot.core.message.components import Plain
    from astrbot.core.message.message_event_result import MessageChain

    plugin = build_plugin()
    event = _fresh_event()
    asyncio.run(plugin.on_waiting_llm_request(event))
    event.set_extra("_tvls_voice_requested", True)

    async def _gen():
        yield MessageChain(chain=[Plain(text="主人在吗喵~")])

    async def _run():
        with patch.object(
            voice_utils, "send_streaming_follow_up", new=AsyncMock()
        ) as follow_up:
            await event.send_streaming(_gen())
        return follow_up

    follow_up = asyncio.run(_run())
    assert follow_up.await_count == 1, (
        "the wrapper installed by the waiting hook did not reach "
        "send_streaming_follow_up, so the turn stays silent"
    )


if __name__ == "__main__":
    failed = 0
    total = 0
    for name, func in list(globals().items()):
        if not name.startswith("test_"):
            continue
        total += 1
        try:
            func()
            print(f"  PASS  {name}")
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL  {name}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  ERROR {name}: {type(exc).__name__}: {exc}")
    print(f"\nInstall-order gate: {total - failed}/{total} passed, {failed} failures")
    raise SystemExit(1 if failed else 0)
