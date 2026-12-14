"""Tests for the tool-call-time voice prefetch (`prefetch_voice_during_stream`).

Production shape this models (conversation 54, 2026-12-14 00:48-00:50):

    wrapper running -> reply text streamed to the platform -> tvls_send_voice
    -> (10-16 s later) wrapper finished -> translate+TTS (8-15 s) -> voice

The 10-16 s between the tool call and the stream end is the model's post-tool
step, pure waiting. v1.13.13 starts translate+TTS at the tool call and reuses
the audio at stream end, so that gap is spent producing the voice instead of
sitting idle. Because the audio is stale the moment the text changes, the
follow-up reuses it ONLY on a byte-identical (`voice_gate_text`-filtered)
match; every other path must rebuild from the delivered text.

CONTROL RUN (AGENTS.md: a green-only run proves nothing): with
`prefetch_voice_during_stream` false, `test_follow_up_reuses...` turns red —
the follow-up translates at the end and the audio the prefetch produced is
never sent. Run this file, then run it with the config flag flipped and confirm
that specific failure.

Run: & "D:\\AstrBotLauncher-0.1.5.5\\AstrBot\\venv\\Scripts\\python.exe" tests\\test_voice_prefetch.py
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, r"D:\AstrBotLauncher-0.1.5.5\AstrBot")
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_text_voice_lang_split import voice_utils  # noqa: E402
from astrbot_plugin_text_voice_lang_split.main import TextVoiceLangSplit  # noqa: E402
from astrbot_plugin_text_voice_lang_split.tools.voice_tool import (  # noqa: E402
    VoiceTool,
)

TOGGLE_PATCH = "astrbot_plugin_text_voice_lang_split.voice_utils.is_tvls_enabled"
SESSION_PATCH = "astrbot_plugin_text_voice_lang_split.voice_utils.session_tts_enabled"


class MockEvent:
    """Mirrors AstrMessageEvent's extras API used by this path."""

    def __init__(self) -> None:
        self._extras: dict = {}
        self.unified_msg_origin = "test:private:1"
        self.send_streaming = None
        self.tracked: list[str] = []

    def get_extra(self, key, default=None):
        return self._extras.get(key, default)

    def set_extra(self, key, value):
        self._extras[key] = value

    def track_temporary_local_file(self, path):
        self.tracked.append(path)


class MockConfig(dict):
    pass


def _config(**overrides) -> MockConfig:
    base = {
        "tts_concurrency": 2,
        "remove_patterns": [],
        "tts_max_chars": 999,
        "enable_llm_voice_tool": True,
        "voice_language": "Japanese",
        "translate_instructions": "",
        "emotion_intensity": "universal_safe",
        "translate_provider": "",
        "translate_timeout": 30.0,
        "prefetch_voice_during_stream": True,
    }
    base.update(overrides)
    return MockConfig(base)


def _context() -> MagicMock:
    ctx = MagicMock()
    ctx.get_using_tts_provider = MagicMock(return_value=MagicMock(name="tts"))
    ctx.get_config = MagicMock(
        return_value=MockConfig({"provider_tts_settings": {"enable": True}})
    )
    ctx.send_message = AsyncMock()
    return ctx


def _plugin(ctx=None, **overrides) -> TextVoiceLangSplit:
    plugin = TextVoiceLangSplit(ctx or _context(), _config(**overrides))
    return plugin


def _gate(text: str):
    return voice_utils.voice_gate_text(text, _config(), [])


def _producer(calls: list[str], tmp: Path, delay: float = 0.0):
    """Fake translate+TTS: records the text and returns one real temp file."""

    async def _produce(context, config, event, text, tts_provider, semaphore):
        calls.append(text)
        if delay:
            await asyncio.sleep(delay)
        else:
            await asyncio.sleep(0)
        path = tmp / f"voice-{len(calls)}.wav"
        path.write_bytes(b"RIFF-test")
        return [(str(path), text)]

    return _produce


def _patches():
    return (
        patch(TOGGLE_PATCH, new=AsyncMock(return_value=True)),
        patch(SESSION_PATCH, new=AsyncMock(return_value=True)),
    )


async def _patched(**unused):
    return None


# ── starting the prefetch ───────────────────────────────────────────


def test_prefetch_requires_the_streaming_wrapper():
    """Without the wrapper nothing would ever consume (or free) the audio."""
    plugin = _plugin()
    event = MockEvent()
    event.set_extra("_tvls_stream_text", "短回复喵~")

    async def _scenario():
        with patch.object(
            voice_utils, "produce_voice_paths", new=AsyncMock(return_value=None)
        ) as produce:
            plugin.start_voice_prefetch(event)
        return produce

    produce = asyncio.run(_scenario())
    assert event.get_extra(voice_utils.VOICE_PREFETCH_KEY) is None
    produce.assert_not_awaited()


def test_prefetch_skips_call_first_turns():
    """No text delivered before the tool call = nothing to translate yet."""
    plugin = _plugin()
    event = MockEvent()
    event._tvls_stream_patched = True

    async def _scenario():
        with patch.object(
            voice_utils, "produce_voice_paths", new=AsyncMock(return_value=None)
        ) as produce:
            plugin.start_voice_prefetch(event)
        return produce

    produce = asyncio.run(_scenario())
    assert event.get_extra(voice_utils.VOICE_PREFETCH_KEY) is None
    produce.assert_not_awaited()


def test_prefetch_skips_text_that_cannot_be_voiced():
    """Over-cap text must not burn a translate request the sender will refuse."""
    plugin = _plugin(tts_max_chars=5)
    event = MockEvent()
    event._tvls_stream_patched = True
    event.set_extra("_tvls_stream_text", "这一句明显超过五个字了喵~")

    async def _scenario():
        with patch.object(
            voice_utils, "produce_voice_paths", new=AsyncMock(return_value=None)
        ) as produce:
            plugin.start_voice_prefetch(event)
        return produce

    produce = asyncio.run(_scenario())
    assert event.get_extra(voice_utils.VOICE_PREFETCH_KEY) is None
    produce.assert_not_awaited()


def test_prefetch_can_be_disabled_by_config():
    plugin = _plugin(prefetch_voice_during_stream=False)
    event = MockEvent()
    event._tvls_stream_patched = True
    event.set_extra("_tvls_stream_text", "短回复喵~")

    async def _scenario():
        with patch.object(
            voice_utils, "produce_voice_paths", new=AsyncMock(return_value=None)
        ) as produce:
            plugin.start_voice_prefetch(event)
        return produce

    produce = asyncio.run(_scenario())
    assert event.get_extra(voice_utils.VOICE_PREFETCH_KEY) is None
    produce.assert_not_awaited()


def test_prefetch_starts_for_delivered_text():
    plugin = _plugin()
    event = MockEvent()
    event._tvls_stream_patched = True
    event.set_extra("_tvls_stream_text", "短回复喵~")
    expected = voice_utils.voice_gate_text("短回复喵~", plugin.config, []).text

    async def _scenario():
        with patch.object(
            voice_utils, "produce_voice_paths", new=_producer([], Path(tempfile.mkdtemp()))
        ):
            plugin.start_voice_prefetch(event)
            await asyncio.sleep(0.01)

    asyncio.run(_scenario())
    prefetch = event.get_extra(voice_utils.VOICE_PREFETCH_KEY)
    assert isinstance(prefetch, voice_utils.VoicePrefetch)
    assert prefetch.text == expected


def test_tool_call_starts_the_prefetch():
    """The wiring lives in the tool: a recorded request also warms the audio."""
    ctx = _context()
    plugin = _plugin(ctx)
    tool = VoiceTool(plugin=plugin)
    event = MockEvent()
    event._tvls_stream_patched = True
    event.set_extra("_tvls_stream_text", "麦克风测试成功喵~")

    async def _scenario():
        with patch.object(
            voice_utils, "produce_voice_paths", new=_producer([], Path(tempfile.mkdtemp()))
        ):
            result = await tool.call(SimpleNamespace(context=SimpleNamespace(event=event)))
        return result

    result = asyncio.run(_scenario())
    assert "Voice request recorded" in result
    assert isinstance(
        event.get_extra(voice_utils.VOICE_PREFETCH_KEY), voice_utils.VoicePrefetch
    )


# ── consuming the prefetch at stream end ────────────────────────────


def _run_follow_up(plugin, event, text: str, *, stream_ok=True):
    """Drive the real `send_streaming_follow_up` with the turn's final text."""
    texts = {event.unified_msg_origin: text}

    async def _scenario():
        with _patches()[0], _patches()[1]:
            await voice_utils.send_streaming_follow_up(
                plugin.context,
                plugin.config,
                event,
                event.unified_msg_origin,
                texts,
                plugin._filter_patterns,
                plugin._tts_semaphore,
                stream_ok=stream_ok,
            )

    asyncio.run(_scenario())


def test_follow_up_reuses_prefetched_audio_when_text_is_unchanged():
    """The whole point: audio produced at tool-call time is what gets sent."""
    tmp = Path(tempfile.mkdtemp())
    calls: list[str] = []
    ctx = _context()
    plugin = _plugin(ctx)
    event = MockEvent()
    event._tvls_stream_patched = True
    event.set_extra("_tvls_stream_text", "麦克风测试成功喵~")
    event.set_extra("_tvls_voice_requested", True)

    async def _scenario():
        with patch.object(voice_utils, "produce_voice_paths", new=_producer(calls, tmp)):
            plugin.start_voice_prefetch(event)
            await asyncio.sleep(0.01)  # the stream keeps flowing after the tool
            await voice_utils.send_streaming_follow_up(
                ctx,
                plugin.config,
                event,
                event.unified_msg_origin,
                {event.unified_msg_origin: "麦克风测试成功喵~"},
                plugin._filter_patterns,
                plugin._tts_semaphore,
            )

    asyncio.run(_scenario())
    assert len(calls) == 1, f"audio was produced twice: {calls}"
    ctx.send_message.assert_awaited_once()
    assert event.tracked == [str(tmp / "voice-1.wav")], (
        "the reused file must be tracked so the pipeline deletes it"
    )
    assert event.get_extra(voice_utils.VOICE_PREFETCH_KEY) is None
    assert event.get_extra("_tvls_deferred_voice_sent") is True


def test_changed_text_discards_the_prefetch_and_rebuilds():
    """A reply the model extends after the tool call must not be voiced stale."""
    tmp = Path(tempfile.mkdtemp())
    calls: list[str] = []
    ctx = _context()
    plugin = _plugin(ctx)
    event = MockEvent()
    event._tvls_stream_patched = True
    event.set_extra("_tvls_stream_text", "前半句喵~")
    event.set_extra("_tvls_voice_requested", True)

    async def _scenario():
        with patch.object(voice_utils, "produce_voice_paths", new=_producer(calls, tmp)):
            plugin.start_voice_prefetch(event)
            await asyncio.sleep(0.01)
            await voice_utils.send_streaming_follow_up(
                ctx,
                plugin.config,
                event,
                event.unified_msg_origin,
                {event.unified_msg_origin: "前半句喵~，后半句补充喵~"},
                plugin._filter_patterns,
                plugin._tts_semaphore,
            )

    asyncio.run(_scenario())
    first = voice_utils.voice_gate_text("前半句喵~", plugin.config, []).text
    second = voice_utils.voice_gate_text(
        "前半句喵~，后半句补充喵~", plugin.config, []
    ).text
    assert calls == [first, second], calls
    assert not (tmp / "voice-1.wav").exists(), "stale audio was not deleted"
    ctx.send_message.assert_awaited_once()


def test_failed_stream_discards_the_prefetch():
    tmp = Path(tempfile.mkdtemp())
    calls: list[str] = []
    ctx = _context()
    plugin = _plugin(ctx)
    event = MockEvent()
    event._tvls_stream_patched = True
    event.set_extra("_tvls_stream_text", "短回复喵~")

    async def _scenario():
        with patch.object(voice_utils, "produce_voice_paths", new=_producer(calls, tmp)):
            plugin.start_voice_prefetch(event)
            await asyncio.sleep(0.01)
            await voice_utils.send_streaming_follow_up(
                ctx,
                plugin.config,
                event,
                event.unified_msg_origin,
                {event.unified_msg_origin: "短回复喵~"},
                plugin._filter_patterns,
                plugin._tts_semaphore,
                stream_ok=False,
            )

    asyncio.run(_scenario())
    assert not (tmp / "voice-1.wav").exists(), "the unsent audio was left on disk"
    ctx.send_message.assert_not_awaited()


def test_prefetch_failure_is_not_retried():
    """One attempt, made earlier — not two."""
    calls: list[str] = []

    async def _failing(context, config, event, text, tts_provider, semaphore):
        calls.append(text)
        await asyncio.sleep(0)
        return None

    ctx = _context()
    plugin = _plugin(ctx)
    event = MockEvent()
    event._tvls_stream_patched = True
    event.set_extra("_tvls_stream_text", "短回复喵~")

    async def _scenario():
        with patch.object(voice_utils, "produce_voice_paths", new=_failing):
            plugin.start_voice_prefetch(event)
            await asyncio.sleep(0.01)
            await voice_utils.send_streaming_follow_up(
                ctx,
                plugin.config,
                event,
                event.unified_msg_origin,
                {event.unified_msg_origin: "短回复喵~"},
                plugin._filter_patterns,
                plugin._tts_semaphore,
            )

    asyncio.run(_scenario())
    assert len(calls) == 1, f"the failed prefetch was retried: {calls}"
    ctx.send_message.assert_not_awaited()


def test_follow_up_waits_for_a_prefetch_still_running():
    """The prefetch usually finishes inside the stream; when it does not, the
    follow-up waits for it instead of starting a second translate."""
    tmp = Path(tempfile.mkdtemp())
    calls: list[str] = []
    ctx = _context()
    plugin = _plugin(ctx)
    event = MockEvent()
    event._tvls_stream_patched = True
    event.set_extra("_tvls_stream_text", "慢一点的回复喵~")
    event.set_extra("_tvls_voice_requested", True)

    async def _scenario():
        with patch.object(
            voice_utils, "produce_voice_paths", new=_producer(calls, tmp, delay=0.05)
        ):
            plugin.start_voice_prefetch(event)
            # No sleep: the stream ends before translate+TTS finishes.
            await voice_utils.send_streaming_follow_up(
                ctx,
                plugin.config,
                event,
                event.unified_msg_origin,
                {event.unified_msg_origin: "慢一点的回复喵~"},
                plugin._filter_patterns,
                plugin._tts_semaphore,
            )

    asyncio.run(_scenario())
    assert len(calls) == 1, calls
    ctx.send_message.assert_awaited_once()


# ── helpers ─────────────────────────────────────────────────────────


def test_discard_is_idempotent_and_safe_on_unknown_values():
    voice_utils.discard_voice_prefetch(None)
    voice_utils.discard_voice_prefetch("not-a-prefetch")

    async def _scenario():
        task = asyncio.create_task(asyncio.sleep(0.05))
        prefetch = voice_utils.VoicePrefetch(text="x", task=task)
        voice_utils.discard_voice_prefetch(prefetch)
        voice_utils.discard_voice_prefetch(prefetch)
        assert prefetch.consumed is True
        assert task.cancelled() or task.cancelling()

    asyncio.run(_scenario())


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
    print(f"\nVoice prefetch: {total - failed}/{total} passed, {failed} failures")
    raise SystemExit(1 if failed else 0)
