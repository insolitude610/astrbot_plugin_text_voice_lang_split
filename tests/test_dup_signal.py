"""The duplicate signal must be TRUE exactly when the reply preceded the tool.

Corpus evidence (conversation 54): "the model had already emitted reply text
when it called the voice tool" is the duplicate condition —

    write-first, reply BEFORE tool : 6 turns -> 6 duplicates
    write-first, reply AFTER  tool : 35 turns -> 0 duplicates
    call-first,  reply AFTER  tool : 7 turns -> 0 duplicates

The wrapper sets `_tvls_text_seen` the moment it forwards non-empty text, and
`VoiceTool.call()` reads it. These tests pin that contract, using the REAL
production modules (no copied logic), so a regression in either side fails here.

Run: & "D:\\AstrBotLauncher-0.1.5.5\\AstrBot\\venv\\Scripts\\python.exe" tests\\test_dup_signal.py
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

_HERE = Path(__file__).resolve()
sys.path.insert(0, r"D:\AstrBotLauncher-0.1.5.5\AstrBot")
sys.path.insert(0, str(_HERE.parents[2]))

from astrbot.core.message.components import Plain  # noqa: E402
from astrbot.core.message.message_event_result import MessageChain  # noqa: E402

from astrbot_plugin_text_voice_lang_split.main import (  # noqa: E402
    TextVoiceLangSplit,
)
from astrbot_plugin_text_voice_lang_split.tools.voice_tool import (  # noqa: E402
    VoiceTool,
)

_TEXT_SEEN = "_tvls_text_seen"
_REQUESTED = "_tvls_voice_requested"


class FakeEvent:
    def __init__(self) -> None:
        self._extras: dict = {}
        self.unified_msg_origin = "test:private:1"
        self.send_streaming = None
        self.received: list[str] = []

    def get_extra(self, key, default=None):
        return self._extras.get(key, default)

    def set_extra(self, key, value):
        self._extras[key] = value

    def track_temporary_local_file(self, path):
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


async def _platform(stream, *a, **kw):
    async for _ in stream:
        pass


def install(plugin, event) -> None:
    event.send_streaming = _platform
    asyncio.run(plugin.on_waiting_llm_request(event))


def drive_text(event, plugin, text: str) -> None:
    """Push one text chunk through the wrapper (which sets the signal)."""

    async def _gen():
        yield MessageChain(chain=[Plain(text=text)])

    async def _run():
        with patch(
            "astrbot_plugin_text_voice_lang_split.voice_utils."
            "send_streaming_follow_up",
            new=AsyncMock(),
        ):
            await event.send_streaming(_gen())

    asyncio.run(_run())


# ── the signal is set by the wrapper, and only by real text ─────────────────


def test_wrapper_sets_the_signal_when_it_emits_text():
    plugin = build_plugin()
    event = FakeEvent()
    install(plugin, event)
    assert event.get_extra(_TEXT_SEEN) is None, "signal must start unset"
    drive_text(event, plugin, "主人在吗喵~")
    assert event.get_extra(_TEXT_SEEN) is True, (
        "the wrapper forwarded text but did not record it; the duplicate "
        "condition would be invisible to the tool"
    )


def test_signal_stays_unset_when_no_text_is_emitted():
    """A tool-only step emits no text; the signal must stay unset."""
    plugin = build_plugin()
    event = FakeEvent()
    install(plugin, event)

    async def _empty():
        yield MessageChain(chain=[])

    async def _run():
        with patch(
            "astrbot_plugin_text_voice_lang_split.voice_utils."
            "send_streaming_follow_up",
            new=AsyncMock(),
        ):
            await event.send_streaming(_empty())

    asyncio.run(_run())
    assert not event.get_extra(_TEXT_SEEN, False), (
        "an empty chain must not mark the reply as written"
    )


# ── the tool reports the condition (observability, no behaviour change) ─────


def _run_tool(event) -> str:
    plugin = build_plugin()
    plugin.delivered_voice_text = MagicMock(return_value="")
    plugin.voice_gate_for_text = MagicMock()
    tool = VoiceTool(plugin=plugin)

    async def _call():
        with patch(
            "astrbot_plugin_text_voice_lang_split.tools.voice_tool.voice_utils."
            "voice_gate_env",
            new=AsyncMock(return_value=type("E", (), {"ok": True, "reason": ""})()),
        ):
            return await tool.call(_ctx(event))

    return asyncio.run(_call())


def _ctx(event):
    ctx = MagicMock()
    ctx.context.event = event
    return ctx


def test_tool_still_only_records_a_request():
    """Invariant: the tool never services the voice itself."""
    event = FakeEvent()
    event.set_extra(_TEXT_SEEN, True)
    result = _run_tool(event)
    assert isinstance(result, str) and result
    assert event.get_extra(_REQUESTED) is True
    assert not event.get_extra("_tvls_deferred_voice_sent", False), (
        "the tool must not consume the turn's single voice attempt"
    )


def test_tool_records_the_signal_but_does_not_act_on_it():
    """The flag is observed, not enforced: both shapes return the same contract."""
    seen = FakeEvent()
    seen.set_extra(_TEXT_SEEN, True)
    out_seen = _run_tool(seen)

    unseen = FakeEvent()
    out_unseen = _run_tool(unseen)

    assert out_seen == out_unseen, (
        "the tool's reply must not vary with the signal while it is "
        "observability-only; otherwise the model sees an unmeasured change"
    )
    assert seen.get_extra(_TEXT_SEEN) is True
    assert not unseen.get_extra(_TEXT_SEEN, False)


def test_signal_is_cleared_between_turns():
    """A reused event object must not carry the signal into the next turn."""
    plugin = build_plugin()
    event = FakeEvent()
    event.set_extra(_TEXT_SEEN, True)
    plugin._reset_turn_state(event)
    assert not event.get_extra(_TEXT_SEEN, False), (
        "the reset must clear the signal, or turn 2 would look like a duplicate"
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
    print(f"\nDuplicate-signal gate: {total - failed}/{total} passed, {failed} failures")
    raise SystemExit(1 if failed else 0)
