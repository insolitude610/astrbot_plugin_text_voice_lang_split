"""Regression tests for the two defects seen on 2026-12-05 14:26.

REAL EVENT (conversation 54, seq 349-352):
    seq 349  assistant, tool_calls=['tvls_send_voice'], text=A  (36 chars)
             A = "喂喂——Nova又来啦，主人现在到底能不能听见Nova软乎乎的声音呀喵~"
    seq 350  tool      "Voice request recorded..."
    seq 351  assistant ""              <- ordered silence, empty completion
    seq 352  assistant "喵~"            <- fallback emitted a SUFFIX of A

Log:
    14:26:05  Voice tool recorded (reply_written_before_tool=True)
    14:26:10  OpenAI completion has no usable output -> Switched to fallback
    14:26:27  Streaming wrapper finished (delivered_chars=38)
    14:26:27  Streaming voice skipped (empty: 1/98 chars)

DEFECT 1 — the user saw the reply AND an extra trailing "喵~".
DEFECT 2 — no voice: the wrapper delivered 38 chars but the voice gate was
           handed a 1-char string, because `_streaming_texts[umo]` is seeded by
           `on_llm_response` (which saw the fallback's "喵~") and was only
           overwritten by the wrapper when `swallowed or dropped_repeat` was set
           — neither was, so the short seed survived and the gate refused it.

Both are pinned here against the REAL production modules.

Run: & "D:\\AstrBotLauncher-0.1.5.5\\AstrBot\\venv\\Scripts\\python.exe" tests\\test_redundant_tail.py
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

_HERE = Path(__file__).resolve()
sys.path.insert(0, r"D:\AstrBotLauncher-0.1.5.5\AstrBot")
sys.path.insert(0, str(_HERE.parents[2]))

from astrbot.core.message.components import Plain  # noqa: E402
from astrbot.core.message.message_event_result import MessageChain  # noqa: E402

from astrbot_plugin_text_voice_lang_split import voice_utils  # noqa: E402
from astrbot_plugin_text_voice_lang_split.main import (  # noqa: E402
    TextVoiceLangSplit,
    _is_redundant_tail,
)

# The exact strings from the 14:26 turn.
_REPLY = "喂喂——Nova又来啦，主人现在到底能不能听见Nova软乎乎的声音呀喵~"
_TAIL = "喵~"

# A legitimate follow-up that must NEVER be dropped, even though the turn is
# shaped like a duplicate. It shares no suffix with the reply.
_NEW_REPLY = "主人稍等，我去查一下今天的天气喵~"
_NEW_ANSWER = "查到了，今天下午有雨，主人记得带伞喵~"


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
    plugin.config = {"enable_llm_voice_tool": True, "tts_max_chars": 98}
    return plugin


async def _platform(stream, *a, **kw):
    async for _ in stream:
        pass


def make_stream(*texts: str):
    async def _gen():
        for t in texts:
            yield MessageChain(chain=[Plain(text=t)])

    return _gen()


def drive(
    event,
    texts,
    *,
    voice_requested: bool = True,
):
    """Run one turn through the installed wrapper."""
    if voice_requested:
        event.set_extra("_tvls_voice_requested", True)

    async def _run():
        wrapped = event.send_streaming
        with patch.object(
            voice_utils, "send_streaming_follow_up", new=AsyncMock()
        ) as follow_up:
            await wrapped(make_stream(*texts))
        return follow_up

    return asyncio.run(_run())


def _turn(*, texts, seed=None, voice_requested=True):
    plugin = build_plugin()
    event = FakeEvent()
    if seed is not None:
        plugin._streaming_texts[event.unified_msg_origin] = seed

    # The recorder must be installed BEFORE the plugin wraps it: the wrapper
    # captures `original = event.send_streaming` at install time.
    async def _recorder(stream, *a, **kw):
        async for chain in stream:
            event.received.append(chain.get_plain_text())

    event.send_streaming = _recorder
    asyncio.run(plugin.on_waiting_llm_request(event))
    follow_up = drive(event, texts, voice_requested=voice_requested)
    return plugin, event, follow_up


def _spoken(plugin, event) -> str:
    return str(plugin._streaming_texts.get(event.unified_msg_origin) or "")


# ── DEFECT 1: the redundant tail must not reach the user ────────────────────


def test_redundant_tail_helper_accepts_the_measured_case():
    assert _is_redundant_tail(_TAIL, "", _REPLY) is True


def test_redundant_tail_helper_rejects_a_real_follow_up():
    """A genuinely new continuation is not a suffix; it must be kept."""
    assert _is_redundant_tail(_NEW_ANSWER, "", _NEW_REPLY) is False


def test_redundant_tail_helper_rejects_longer_text():
    assert _is_redundant_tail(_REPLY + "还有更多", "", _REPLY) is False


def test_redundant_tail_helper_ignores_empty_inputs():
    assert _is_redundant_tail("", "", _REPLY) is False
    assert _is_redundant_tail(_TAIL, "", "") is False


def test_measured_redundant_tail_is_dropped():
    """The 14:26 shape: the user must see the reply only, not the trailing 喵~."""
    _, event, _ = _turn(texts=[_REPLY, _TAIL], seed=_TAIL)
    assert event.received == [_REPLY], (
        f"the redundant tail reached the user: {event.received!r}"
    )


def test_legitimate_follow_up_still_reaches_the_user():
    _, event, _ = _turn(texts=[_NEW_REPLY, _NEW_ANSWER])
    assert event.received == [_NEW_REPLY, _NEW_ANSWER], (
        f"a legitimate follow-up was dropped: {event.received!r}"
    )


# ── DEFECT 2: the delivered stream must win over a shorter seed ────────────


def test_delivered_text_wins_over_a_shorter_seed():
    """The wrapper knows what the user received; a 1-char seed must not win.

    This is the exact bug: seed "喵~" (1 effective char) vs delivered 38 chars.
    """
    plugin, event, follow_up = _turn(texts=[_REPLY], seed=_TAIL)
    spoken = _spoken(plugin, event)
    assert spoken == _REPLY.strip(), (
        "the voice source should be the delivered stream, not the short seed "
        f"(got {spoken!r})"
    )
    assert follow_up.await_count == 1


def test_seed_is_used_when_the_stream_delivers_nothing():
    """A stream that forwarded nothing must not erase an existing seed."""
    plugin, event, _ = _turn(texts=["   "], seed=_REPLY)
    assert _spoken(plugin, event) == _REPLY.strip(), (
        "an empty stream erased the turn's voice text"
    )


def test_voice_source_is_cleared_when_nothing_anywhere():
    plugin, event, _ = _turn(texts=["   "], seed=None)
    assert _spoken(plugin, event) == ""


def test_equal_length_seed_and_delivery_keeps_the_delivery():
    plugin, event, _ = _turn(texts=[_REPLY], seed=_REPLY)
    assert _spoken(plugin, event) == _REPLY.strip()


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
    print(f"\nRedundant-tail gate: {total - failed}/{total} passed, {failed} failures")
    raise SystemExit(1 if failed else 0)
