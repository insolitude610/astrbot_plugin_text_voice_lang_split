"""Pipeline smoke test (C): the voice paths through the REAL plugin with
mocked providers.

Covered paths:

- Inline (tool disabled): on_decorating_result → translate → TTS → Record
- Turn-end (tool enabled): decoration never voices; after_message_sent records
  the shipped text and services the request once `on_llm_response` has marked
  the final response
- Streaming: patched send_streaming wrapper → send_streaming_follow_up
- Failure/guard rails: cap refusal, empty turn, dangling request, no
  `clear_extra(key)` call anywhere

Run: & "D:\\AstrBotLauncher-0.1.5.5\\AstrBot\\venv\\Scripts\\python.exe" tests\\test_smoke.py
"""

import asyncio
import os
import re
import sys
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, r"D:\AstrBotLauncher-0.1.5.5\AstrBot")
sys.path.insert(0, r"D:\AstrBotLauncher-0.1.5.5\AstrBot\data\plugins")

from astrbot_plugin_text_voice_lang_split import text_utils, voice_utils  # noqa: E402
from astrbot_plugin_text_voice_lang_split.main import (  # noqa: E402
    TextVoiceLangSplit,
    _collapse_verbatim_repeat,
)

from astrbot.api.event import MessageChain  # noqa: E402
from astrbot.core.message.components import Plain, Record  # noqa: E402
from astrbot.core.message.message_event_result import (  # noqa: E402
    MessageEventResult,
    ResultContentType,
)

PLUGIN_DIR = Path(
    r"D:\AstrBotLauncher-0.1.5.5\AstrBot\data\plugins\astrbot_plugin_text_voice_lang_split"
)
TTS_PATCH_VU = "astrbot_plugin_text_voice_lang_split.voice_utils.session_tts_enabled"
LOGGER_PATCH = "astrbot_plugin_text_voice_lang_split.main.logger"
PRODUCE_PATCH = "astrbot_plugin_text_voice_lang_split.voice_utils.produce_voice_paths"


class MockConfig(dict):
    def get(self, key, default=None):
        return super().get(key, default)


class MockEvent:
    def __init__(self):
        self._extras = {}
        self._tracked = []
        self._result = None
        self.unified_msg_origin = "smoke:group:1"

    def get_extra(self, key, default=None):
        return self._extras.get(key, default)

    def set_extra(self, key, value):
        self._extras[key] = value

    # Mirrors AstrMessageEvent.clear_extra(self): no key argument exists.
    def clear_extra(self):
        self._extras.clear()

    def track_temporary_local_file(self, path):
        self._tracked.append(path)

    def set_result(self, result):
        self._result = result

    def get_result(self):
        return self._result

    def clear_result(self):
        """Mirrors AstrMessageEvent.clear_result(self): drops the pending result."""
        self._result = None

    async def send_streaming(self, stream, *args, **kwargs):
        if stream is not None:
            async for _ in stream:
                pass

    # Mirrors AstrMessageEvent: the post-send hook reads both.
    plugins_name = None

    def is_stopped(self):
        return False


class MockResult:
    def __init__(self):
        self.chain = []
        self.result_content_type = None
        self.use_t2i_ = None

    def is_llm_result(self):
        return True


def _temp_audio():
    fd, path = tempfile.mkstemp(suffix=".mp3")
    os.close(fd)
    return path


def build_plugin(config_dict=None):
    base = {
        "tts_concurrency": 2,
        "remove_patterns": [],
        "tts_max_chars": 0,
        "enable_llm_voice_tool": False,
        "voice_language": "Japanese",
        "translate_instructions": "",
        "emotion_intensity": "auto",
        "translate_provider": "",
        "translate_timeout": 30.0,
    }
    if config_dict:
        base.update(config_dict)
    config = MockConfig(base)
    ctx = MagicMock()
    ctx.add_llm_tools = MagicMock()
    ctx.get_current_chat_provider_id = AsyncMock(return_value="smoke_provider")
    ctx.get_config = MagicMock(
        return_value=MockConfig({"provider_tts_settings": {"enable": True}})
    )
    llm_resp = MagicMock()
    llm_resp.completion_text = "translated text"
    ctx.llm_generate = AsyncMock(return_value=llm_resp)
    ctx.send_message = AsyncMock()
    ctx.get_using_tts_provider = MagicMock(return_value=None)
    plugin = TextVoiceLangSplit(ctx, config)
    return plugin, ctx


def _event_with(text):
    event = MockEvent()
    result = MockResult()
    result.chain.append(Plain(text))
    event.set_result(result)
    return event, result


# ── inline path (tool disabled) ──────────────────────────────────────


def test_non_streaming_path():
    plugin, ctx = build_plugin()
    audio = _temp_audio()
    tts = MagicMock()
    tts.get_audio = AsyncMock(return_value=audio)
    ctx.get_using_tts_provider = MagicMock(return_value=tts)

    event, result = _event_with("hello world")

    with patch(TTS_PATCH_VU, new=AsyncMock(return_value=True)):
        asyncio.run(plugin.on_decorating_result(event))

    records = [c for c in result.chain if isinstance(c, Record)]
    assert len(records) == 1, "exactly one Record must be appended"
    assert records[0].file == audio
    assert result.result_content_type == ResultContentType.GENERAL_RESULT
    assert result.use_t2i_ is False
    assert audio in event._tracked, "audio must be tracked on the event"


def test_non_streaming_translation_failure_text_only():
    plugin, ctx = build_plugin()
    tts = MagicMock()
    tts.get_audio = AsyncMock(return_value="/unused")
    ctx.get_using_tts_provider = MagicMock(return_value=tts)
    ctx.llm_generate = AsyncMock(side_effect=RuntimeError("boom"))

    event, result = _event_with("hello world")

    with patch(TTS_PATCH_VU, new=AsyncMock(return_value=True)):
        asyncio.run(plugin.on_decorating_result(event))

    assert not any(isinstance(c, Record) for c in result.chain), (
        "no voice on translation failure"
    )
    assert result.result_content_type == ResultContentType.GENERAL_RESULT


# ── tool mode: decoration is text-only, voice is serviced at turn end ─


def test_tool_mode_decoration_blocks_builtin_tts():
    plugin, ctx = build_plugin({"enable_llm_voice_tool": True})
    tts = MagicMock()
    tts.get_audio = AsyncMock(return_value=_temp_audio())
    ctx.get_using_tts_provider = MagicMock(return_value=tts)

    event, result = _event_with("hello world")

    with patch(TTS_PATCH_VU, new=AsyncMock(return_value=True)):
        asyncio.run(plugin.on_decorating_result(event))

    assert not any(isinstance(c, Record) for c in result.chain), (
        "tool mode must never voice inline"
    )
    assert result.result_content_type == ResultContentType.GENERAL_RESULT, (
        "GENERAL_RESULT is what blocks the built-in TTS double-voice"
    )
    assert result.use_t2i_ is False
    assert ctx.send_message.await_count == 0


# ── duplicate post-tool text suppression ────────────────────────────


def _tool_mode_event(text, delivered, *, decorated=True, final=True, requested=True):
    event, result = _event_with(text)
    if decorated:
        event.set_extra("_tvls_decorated", True)
    if final:
        event.set_extra("_tvls_final_seen", True)
    if requested:
        event.set_extra("_tvls_voice_requested", True)
    event.set_extra("_tvls_pipeline_delivered", list(delivered))
    return event, result


def _build_voiced_tool_plugin(config=None):
    plugin, ctx = build_plugin(config or {"enable_llm_voice_tool": True})
    tts = MagicMock()
    tts.get_audio = AsyncMock(return_value=_temp_audio())
    ctx.get_using_tts_provider = MagicMock(return_value=tts)
    ctx.llm_generate = AsyncMock(side_effect=lambda **kw: _echo_translation(kw))
    return plugin, ctx


def test_duplicate_post_tool_text_is_suppressed_and_voiced_once():
    plugin, ctx = _build_voiced_tool_plugin()
    event, result = _tool_mode_event("the reply", ["the reply"])

    async def run():
        with patch(TTS_PATCH_VU, new=AsyncMock(return_value=True)):
            await plugin.on_decorating_result(event)
            await asyncio.sleep(0.3)
            await plugin.after_message_sent(event)
            await asyncio.sleep(0.1)

    asyncio.run(run())

    assert result.chain == [], "the identical duplicate must not be delivered"
    assert result.result_content_type == ResultContentType.GENERAL_RESULT
    assert result.use_t2i_ is False
    assert ctx.send_message.await_count == 1, "exactly one voice for the turn"
    record = ctx.send_message.call_args[0][1].chain[0]
    assert isinstance(record, Record) and record.text == "the reply", (
        f"the voice must speak the delivered text once, got {record.text!r}"
    )
    assert event.get_extra("_tvls_deferred_voice_sent") is True


def test_duplicate_suppression_matches_the_production_order():
    plugin, ctx = _build_voiced_tool_plugin()
    event, _first = _event_with("the reply")
    duplicate = MockResult()
    duplicate.chain.append(Plain("the reply"))

    async def run():
        with patch(TTS_PATCH_VU, new=AsyncMock(return_value=True)):
            # Step 1: the reply is decorated and delivered before the tool runs.
            await plugin.on_decorating_result(event)
            event.set_extra("_tvls_voice_requested", True)  # the tool call
            await plugin.after_message_sent(event)
            await plugin.on_llm_response(event, _llm_response("the reply"))
            # Step 2: the model repeats the reply after the tool result.
            event.set_result(duplicate)
            await plugin.on_decorating_result(event)
            await asyncio.sleep(0.3)

    asyncio.run(run())

    assert duplicate.chain == []
    assert ctx.send_message.await_count == 1
    assert ctx.send_message.call_args[0][1].chain[0].text == "the reply"

    # A later turn-end hook must not spawn a second voice.
    asyncio.run(plugin.after_message_sent(event))
    assert ctx.send_message.await_count == 1


def test_duplicate_suppression_skips_media_chains():
    plugin, ctx = _build_voiced_tool_plugin()
    event, result = _tool_mode_event("the reply", ["the reply"])
    result.chain.append(Record(file="pending-image"))

    with patch(TTS_PATCH_VU, new=AsyncMock(return_value=True)):
        asyncio.run(plugin.on_decorating_result(event))

    assert len(result.chain) == 2, "a chain with media must never be suppressed"
    assert ctx.send_message.await_count == 0


def test_duplicate_suppression_requires_identical_text():
    plugin, _ = _build_voiced_tool_plugin()
    event, result = _tool_mode_event("the reply", ["something else"])

    with patch(TTS_PATCH_VU, new=AsyncMock(return_value=True)):
        asyncio.run(plugin.on_decorating_result(event))

    assert len(result.chain) == 1


def test_duplicate_suppression_requires_a_voice_request():
    plugin, _ = _build_voiced_tool_plugin()
    event, result = _tool_mode_event("the reply", ["the reply"], requested=False)

    with patch(TTS_PATCH_VU, new=AsyncMock(return_value=True)):
        asyncio.run(plugin.on_decorating_result(event))

    assert len(result.chain) == 1


def test_duplicate_suppression_requires_delivered_text():
    plugin, _ = _build_voiced_tool_plugin()
    event, result = _tool_mode_event("the reply", [])

    with patch(TTS_PATCH_VU, new=AsyncMock(return_value=True)):
        asyncio.run(plugin.on_decorating_result(event))

    assert len(result.chain) == 1


def test_duplicate_suppression_is_tool_mode_only():
    plugin, _ = build_plugin({})
    event, result = _tool_mode_event("the reply", ["the reply"])

    with patch(TTS_PATCH_VU, new=AsyncMock(return_value=True)):
        asyncio.run(plugin.on_decorating_result(event))

    assert len(result.chain) == 1


def test_duplicate_suppression_only_applies_to_later_messages():
    plugin, _ = _build_voiced_tool_plugin()
    event, result = _tool_mode_event("the reply", ["the reply"], decorated=False)

    with patch(TTS_PATCH_VU, new=AsyncMock(return_value=True)):
        asyncio.run(plugin.on_decorating_result(event))

    assert len(result.chain) == 1, "the first delivered message must never be dropped"


def test_duplicate_suppression_requires_a_usable_voice_environment():
    plugin, ctx = build_plugin({"enable_llm_voice_tool": True})
    ctx.get_using_tts_provider = MagicMock(return_value=None)
    event, result = _tool_mode_event("the reply", ["the reply"])

    with patch(TTS_PATCH_VU, new=AsyncMock(return_value=True)):
        asyncio.run(plugin.on_decorating_result(event))

    assert len(result.chain) == 1, "no text is removed when no voice can be sent"


def test_duplicate_suppression_skips_when_the_turn_voice_would_be_refused():
    plugin, _ = _build_voiced_tool_plugin(
        {"enable_llm_voice_tool": True, "tts_max_chars": 5}
    )
    event, result = _tool_mode_event("T", ["this turn is long", "T"])

    with patch(TTS_PATCH_VU, new=AsyncMock(return_value=True)):
        asyncio.run(plugin.on_decorating_result(event))

    assert len(result.chain) == 1, (
        "the gate uses the whole delivered turn, not only the last entry"
    )


def test_duplicate_suppression_normalizes_whitespace_and_empty_parts():
    plugin, ctx = _build_voiced_tool_plugin()
    event, result = _tool_mode_event("reply", ["reply"])
    result.chain[:] = [Plain("  reply  "), Plain("   ")]

    async def run():
        with patch(TTS_PATCH_VU, new=AsyncMock(return_value=True)):
            await plugin.on_decorating_result(event)
            await asyncio.sleep(0.3)

    asyncio.run(run())
    assert result.chain == []
    assert ctx.send_message.await_count == 1


def test_turn_voice_waits_for_final_delivery_and_voices_the_whole_turn():
    plugin, ctx = build_plugin({"enable_llm_voice_tool": True})
    audio = _temp_audio()
    tts = MagicMock()
    tts.get_audio = AsyncMock(return_value=audio)
    ctx.get_using_tts_provider = MagicMock(return_value=tts)
    # Echo the source text back so the Record's text is the voiced input.
    ctx.llm_generate = AsyncMock(side_effect=lambda **kw: _echo_translation(kw))

    # Step 1: the reply is delivered, but the final response is not known yet.
    event, result = _event_with("first part")
    with patch(TTS_PATCH_VU, new=AsyncMock(return_value=True)):
        asyncio.run(plugin.on_decorating_result(event))
        event.set_extra("_tvls_voice_requested", True)  # tool called after it
        asyncio.run(plugin.after_message_sent(event))
        assert ctx.send_message.await_count == 0, (
            "an intermediate message must not start the voice"
        )

        # Step 2: the final response is produced, then its message ships.
        plugin._streaming_texts[event.unified_msg_origin] = "second part"
        asyncio.run(plugin.on_llm_response(event, _llm_response("second part")))
        result2 = MockResult()
        result2.chain.append(Plain("second part"))
        event.set_result(result2)

        async def run():
            await plugin.after_message_sent(event)
            await asyncio.sleep(0.3)

        asyncio.run(run())

    assert ctx.send_message.await_count == 1, "exactly one voice for the turn"
    chain = ctx.send_message.call_args[0][1]
    assert isinstance(chain.chain[0], Record) and chain.chain[0].file == audio
    assert chain.chain[0].text == "first part second part", (
        f"the voice must carry the whole turn, got {chain.chain[0].text!r}"
    )
    assert event.get_extra("_tvls_deferred_voice_sent") is True


def test_turn_voice_refused_over_cap_with_warning():
    plugin, ctx = build_plugin({"enable_llm_voice_tool": True, "tts_max_chars": 5})
    tts = MagicMock()
    tts.get_audio = AsyncMock(return_value=_temp_audio())
    ctx.get_using_tts_provider = MagicMock(return_value=tts)

    event, result = _event_with("this reply is far too long to voice")
    fake_logger = MagicMock()

    with (
        patch(TTS_PATCH_VU, new=AsyncMock(return_value=True)),
        patch(LOGGER_PATCH, new=fake_logger),
    ):
        # The reply is delivered (and recorded) while the tool request is live,
        # then the turn ends with an empty final response.
        asyncio.run(plugin.on_decorating_result(event))
        event.set_extra("_tvls_voice_requested", True)
        asyncio.run(plugin.after_message_sent(event))
        asyncio.run(plugin.on_llm_response(event, _llm_response("")))

    assert ctx.send_message.await_count == 0, "over-cap voice must not be sent"
    assert fake_logger.warning.called, "the skip must be logged at WARNING"
    logged = " ".join(
        " ".join(str(a) for a in call.args)
        for call in fake_logger.warning.call_args_list
    )
    assert "too_long" in logged, f"the reason must be logged, got {logged!r}"
    assert "/5 chars" in logged, f"the cap must be logged, got {logged!r}"
    assert re.search(r"too_long: \d+/5 chars", logged), (
        f"both lengths must be logged, got {logged!r}"
    )


def test_turn_voice_empty_turn_logs_warning():
    plugin, ctx = build_plugin({"enable_llm_voice_tool": True})
    ctx.get_using_tts_provider = MagicMock(return_value=MagicMock())
    event = MockEvent()
    event.set_extra("_tvls_voice_requested", True)
    fake_logger = MagicMock()

    with (
        patch(TTS_PATCH_VU, new=AsyncMock(return_value=True)),
        patch(LOGGER_PATCH, new=fake_logger),
    ):
        asyncio.run(plugin.on_llm_response(event, _llm_response("")))

    assert ctx.send_message.await_count == 0
    assert fake_logger.warning.called, "an empty turn must not fail silently"
    assert event.get_extra("_tvls_deferred_voice_sent") is None, (
        "a turn with no decorated delivery must stay retryable, not consumed"
    )


# ── buffered turns (provider_settings.buffer_intermediate_messages) ──
# With buffering the whole tool-loop turn ships as ONE result at the very end,
# so the final response can be produced before anything has been delivered.


def test_turn_voice_services_a_merged_multi_plain_delivery():
    plugin, ctx = build_plugin({"enable_llm_voice_tool": True})
    audio = _temp_audio()
    tts = MagicMock()
    tts.get_audio = AsyncMock(return_value=audio)
    ctx.get_using_tts_provider = MagicMock(return_value=tts)
    ctx.llm_generate = AsyncMock(side_effect=lambda **kw: _echo_translation(kw))

    event = MockEvent()
    result = MockResult()
    result.chain.extend([Plain("first part"), Plain("second part")])
    event.set_result(result)
    event.set_extra("_tvls_voice_requested", True)

    with patch(TTS_PATCH_VU, new=AsyncMock(return_value=True)):
        asyncio.run(plugin.on_decorating_result(event))
        assert not any(isinstance(c, Record) for c in result.chain), (
            "tool mode must not voice inline"
        )
        asyncio.run(plugin.on_llm_response(event, _llm_response("second part")))

        async def run():
            await plugin.after_message_sent(event)
            await asyncio.sleep(0.3)

        asyncio.run(run())

    assert ctx.send_message.await_count == 1, "a merged turn must voice exactly once"
    chain = ctx.send_message.call_args[0][1]
    assert isinstance(chain.chain[0], Record)
    assert chain.chain[0].text == "first part second part", (
        f"the voice must carry the merged turn, got {chain.chain[0].text!r}"
    )
    assert event.get_extra("_tvls_deferred_voice_sent") is True


def test_turn_voice_pending_until_the_merged_reply_is_delivered():
    """Empty final response + nothing delivered yet = wait, do not consume."""
    plugin, ctx = build_plugin({"enable_llm_voice_tool": True})
    audio = _temp_audio()
    tts = MagicMock()
    tts.get_audio = AsyncMock(return_value=audio)
    ctx.get_using_tts_provider = MagicMock(return_value=tts)
    ctx.llm_generate = AsyncMock(side_effect=lambda **kw: _echo_translation(kw))
    fake_logger = MagicMock()

    event = MockEvent()
    event.set_extra("_tvls_voice_requested", True)

    with (
        patch(TTS_PATCH_VU, new=AsyncMock(return_value=True)),
        patch(LOGGER_PATCH, new=fake_logger),
    ):
        asyncio.run(plugin.on_llm_response(event, _llm_response("")))
        assert ctx.send_message.await_count == 0, (
            "no voice may be spoken before the reply exists"
        )
        assert event.get_extra("_tvls_deferred_voice_sent") is None, (
            "the pending window must stay retryable"
        )
        assert fake_logger.warning.called

        result = MockResult()
        result.chain.append(Plain("merged reply"))
        event.set_result(result)

        async def run():
            await plugin.after_message_sent(event)
            await asyncio.sleep(0.3)

        asyncio.run(run())

    assert ctx.send_message.await_count == 1, (
        "the delivery that finally carries the reply must service the request"
    )
    assert ctx.send_message.call_args[0][1].chain[0].text == "merged reply"
    assert event.get_extra("_tvls_deferred_voice_sent") is True


def test_turn_voice_refusal_consumes_the_request_once():
    """A refusal is terminal: the next delivery must not retry."""
    plugin, ctx = build_plugin({"enable_llm_voice_tool": True, "tts_max_chars": 3})
    tts = MagicMock()
    tts.get_audio = AsyncMock(return_value=_temp_audio())
    ctx.get_using_tts_provider = MagicMock(return_value=tts)

    event, result = _event_with("far too long to voice")
    event.set_extra("_tvls_voice_requested", True)
    event.set_extra("_tvls_final_seen", True)

    with patch(TTS_PATCH_VU, new=AsyncMock(return_value=True)):
        asyncio.run(plugin.after_message_sent(event))

        result2 = MockResult()
        result2.chain.append(Plain("short"))
        event.set_result(result2)

        async def run():
            await plugin.after_message_sent(event)
            await asyncio.sleep(0.2)

        asyncio.run(run())

    assert ctx.send_message.await_count == 0, (
        "a refused request must not be retried on a later delivery"
    )
    assert event.get_extra("_tvls_deferred_voice_sent") is True, (
        "the attempt that was made must stay consumed"
    )


def test_turn_voice_ignores_the_send_message_to_user_fallback():
    """`send_message_to_user` text is not a reply: never voice it."""
    plugin, ctx = build_plugin({"enable_llm_voice_tool": True})
    tts = MagicMock()
    tts.get_audio = AsyncMock(return_value=_temp_audio())
    ctx.get_using_tts_provider = MagicMock(return_value=tts)
    fake_logger = MagicMock()

    event = MockEvent()
    event.set_extra("_tvls_voice_requested", True)
    event.set_extra(
        "_send_message_to_user_current_session_plain_texts", ["tool bubble"]
    )

    with (
        patch(TTS_PATCH_VU, new=AsyncMock(return_value=True)),
        patch(LOGGER_PATCH, new=fake_logger),
    ):
        asyncio.run(plugin.on_llm_response(event, _llm_response("")))

    assert ctx.send_message.await_count == 0, (
        "text sent through send_message_to_user is not the reply"
    )
    assert event.get_extra("_tvls_deferred_voice_sent") is None
    assert fake_logger.warning.called


def test_turn_voice_pending_when_the_delivered_chain_has_no_plain():
    """A forwarded/wrapped result carries no Plain text to speak."""
    plugin, ctx = build_plugin({"enable_llm_voice_tool": True})
    tts = MagicMock()
    tts.get_audio = AsyncMock(return_value=_temp_audio())
    ctx.get_using_tts_provider = MagicMock(return_value=tts)
    fake_logger = MagicMock()

    event = MockEvent()
    result = MockResult()
    result.chain.append(Record(file="/tmp/wrapped.mp3", url="/tmp/wrapped.mp3"))
    event.set_result(result)
    event.set_extra("_tvls_voice_requested", True)
    event.set_extra("_tvls_final_seen", True)

    with (
        patch(TTS_PATCH_VU, new=AsyncMock(return_value=True)),
        patch(LOGGER_PATCH, new=fake_logger),
    ):
        asyncio.run(plugin.after_message_sent(event))

    assert ctx.send_message.await_count == 0
    assert event.get_extra("_tvls_deferred_voice_sent") is None, (
        "a result without plain text must not consume the request"
    )
    assert fake_logger.warning.called


# ── merged turn: the model repeating itself lands inside ONE message ──


def test_merged_turn_collapses_an_adjacent_duplicate_segment():
    plugin, ctx = build_plugin({"enable_llm_voice_tool": True})
    audio = _temp_audio()
    tts = MagicMock()
    tts.get_audio = AsyncMock(return_value=audio)
    ctx.get_using_tts_provider = MagicMock(return_value=tts)
    ctx.llm_generate = AsyncMock(side_effect=lambda **kw: _echo_translation(kw))

    event = MockEvent()
    result = MockResult()
    result.chain.extend([Plain("same line"), Plain("same line")])
    event.set_result(result)
    event.set_extra("_tvls_voice_requested", True)

    with patch(TTS_PATCH_VU, new=AsyncMock(return_value=True)):
        asyncio.run(plugin.on_decorating_result(event))
        plains = [c.text for c in result.chain if isinstance(c, Plain)]
        assert plains == ["same line"], f"expected one segment, got {plains!r}"

        asyncio.run(plugin.on_llm_response(event, _llm_response("same line")))

        async def run():
            await plugin.after_message_sent(event)
            await asyncio.sleep(0.3)

        asyncio.run(run())

    assert ctx.send_message.await_count == 1
    assert ctx.send_message.call_args[0][1].chain[0].text == "same line", (
        "the voice must not repeat the collapsed sentence"
    )


def test_merged_turn_keeps_segments_with_different_text():
    plugin, ctx = build_plugin({"enable_llm_voice_tool": True})
    audio = _temp_audio()
    tts = MagicMock()
    tts.get_audio = AsyncMock(return_value=audio)
    ctx.get_using_tts_provider = MagicMock(return_value=tts)
    ctx.llm_generate = AsyncMock(side_effect=lambda **kw: _echo_translation(kw))

    event = MockEvent()
    result = MockResult()
    result.chain.extend([Plain("first part"), Plain("second part")])
    event.set_result(result)
    event.set_extra("_tvls_voice_requested", True)

    with patch(TTS_PATCH_VU, new=AsyncMock(return_value=True)):
        asyncio.run(plugin.on_decorating_result(event))

    plains = [c.text for c in result.chain if isinstance(c, Plain)]
    assert plains == ["first part", "second part"], (
        f"different text must never be collapsed, got {plains!r}"
    )


def test_adjacent_duplicate_survives_when_the_voice_is_unavailable():
    plugin, ctx = build_plugin({"enable_llm_voice_tool": True})
    ctx.get_using_tts_provider = MagicMock(return_value=None)  # no TTS provider

    event = MockEvent()
    result = MockResult()
    result.chain.extend([Plain("same line"), Plain("same line")])
    event.set_result(result)
    event.set_extra("_tvls_voice_requested", True)

    with patch(TTS_PATCH_VU, new=AsyncMock(return_value=True)):
        asyncio.run(plugin.on_decorating_result(event))

    plains = [c.text for c in result.chain if isinstance(c, Plain)]
    assert plains == ["same line", "same line"], (
        "no voice to gain, so user-visible text must be left untouched"
    )


def test_merged_turn_collapses_a_verbatim_repeated_sentence():
    """meme_manager squashes adjacent Plains, so the repeat is text-level."""
    plugin, ctx = build_plugin({"enable_llm_voice_tool": True})
    audio = _temp_audio()
    tts = MagicMock()
    tts.get_audio = AsyncMock(return_value=audio)
    ctx.get_using_tts_provider = MagicMock(return_value=tts)
    ctx.llm_generate = AsyncMock(side_effect=lambda **kw: _echo_translation(kw))

    sentence = "主人是想把Nova的声音攒起来吗喵~"
    event = MockEvent()
    result = MockResult()
    result.chain.append(Plain(sentence + sentence))
    event.set_result(result)
    event.set_extra("_tvls_voice_requested", True)

    with patch(TTS_PATCH_VU, new=AsyncMock(return_value=True)):
        asyncio.run(plugin.on_decorating_result(event))
        plains = [c.text for c in result.chain if isinstance(c, Plain)]
        assert plains == [sentence], f"expected one sentence, got {plains!r}"

        asyncio.run(plugin.on_llm_response(event, _llm_response(sentence)))

        async def run():
            await plugin.after_message_sent(event)
            await asyncio.sleep(0.3)

        asyncio.run(run())

    assert ctx.send_message.await_count == 1
    spoken = ctx.send_message.call_args[0][1].chain[0].text
    assert spoken == text_utils.filter_text_for_tts(
        sentence, plugin._filter_patterns
    ), f"the voice must speak the sentence once, got {spoken!r}"


def test_repeat_collapse_leaves_non_sentence_repeats_alone():
    # No sentence terminator at the seam: laughter must survive.
    laughter = "哈哈哈哈哈哈哈哈哈哈哈哈哈哈哈哈哈哈"
    assert _collapse_verbatim_repeat(laughter) == laughter

    # Below the minimum half length.
    short = "好的好的"
    assert _collapse_verbatim_repeat(short) == short

    # A real doubled sentence collapses; mixed text does not.
    doubled = "主人今天可真乖喵~主人今天可真乖喵~"
    assert _collapse_verbatim_repeat(doubled) == "主人今天可真乖喵~"
    assert _collapse_verbatim_repeat("第一句喵~第二句喵~") == "第一句喵~第二句喵~"


# ── holding the text until the audio exists (perceived flow) ─────────


def _hold_event(text="hello there"):
    event, result = _event_with(text)
    event.set_extra("_tvls_voice_requested", True)
    event.set_extra("_tvls_final_seen", True)
    return event, result


def test_hold_attaches_the_voice_to_the_same_message():
    plugin, ctx = build_plugin(
        {"enable_llm_voice_tool": True, "hold_text_for_voice_timeout": 5.0}
    )
    audio = _temp_audio()
    tts = MagicMock()
    tts.get_audio = AsyncMock(return_value=audio)
    ctx.get_using_tts_provider = MagicMock(return_value=tts)
    event, result = _hold_event()

    with (
        patch(TTS_PATCH_VU, new=AsyncMock(return_value=True)),
        patch(PRODUCE_PATCH, new=AsyncMock(return_value=[(audio, "chunk")])),
    ):
        asyncio.run(plugin.on_decorating_result(event))

    assert ctx.send_message.await_count == 0, (
        "the pipeline ships the combined chain; the plugin must not send it itself"
    )
    assert [c.text for c in result.chain if isinstance(c, Plain)] == ["hello there"], (
        "the reply text must stay in the chain"
    )
    records = [c for c in result.chain if isinstance(c, Record)]
    assert len(records) == 1 and records[0].file == audio, (
        "the voice must be appended as a Record on the same message"
    )
    assert audio in event._tracked, "the pipeline deletes the tracked audio"
    assert event.get_extra("_tvls_deferred_voice_sent") is True, (
        "the turn-end service must not add a second voice"
    )


def test_hold_gives_up_on_timeout_and_drops_the_voice():
    plugin, ctx = build_plugin(
        {"enable_llm_voice_tool": True, "hold_text_for_voice_timeout": 0.05}
    )
    ctx.get_using_tts_provider = MagicMock(return_value=MagicMock())
    event, result = _hold_event()

    async def slow(*args, **kwargs):
        await asyncio.sleep(5)
        return [("/tmp/never.mp3", "chunk")]

    with (
        patch(TTS_PATCH_VU, new=AsyncMock(return_value=True)),
        patch(PRODUCE_PATCH, new=slow),
    ):
        asyncio.run(plugin.on_decorating_result(event))

    assert ctx.send_message.await_count == 0, "a timeout must not send anything"
    assert [c.text for c in result.chain if isinstance(c, Plain)] == ["hello there"], (
        "the reply must survive a timeout untouched"
    )
    assert event.get_extra("_tvls_deferred_voice_sent") is True, (
        "a timeout must consume the request: a retry would translate the "
        "same text a second time"
    )


def test_hold_aborts_when_voice_generation_fails():
    plugin, ctx = build_plugin(
        {"enable_llm_voice_tool": True, "hold_text_for_voice_timeout": 5.0}
    )
    ctx.get_using_tts_provider = MagicMock(return_value=MagicMock())
    event, result = _hold_event()

    with (
        patch(TTS_PATCH_VU, new=AsyncMock(return_value=True)),
        patch(PRODUCE_PATCH, new=AsyncMock(return_value=None)),
    ):
        asyncio.run(plugin.on_decorating_result(event))

    assert ctx.send_message.await_count == 0
    assert [c.text for c in result.chain if isinstance(c, Plain)] == ["hello there"], (
        "a generation failure must never swallow the reply"
    )
    assert event.get_extra("_tvls_deferred_voice_sent") is True, (
        "the failed attempt must stay consumed (no duplicate retry)"
    )


def test_hold_is_disabled_by_zero_timeout():
    plugin, ctx = build_plugin(
        {"enable_llm_voice_tool": True, "hold_text_for_voice_timeout": 0.0}
    )
    ctx.get_using_tts_provider = MagicMock(return_value=MagicMock())
    event, result = _hold_event()

    with (
        patch(TTS_PATCH_VU, new=AsyncMock(return_value=True)),
        patch(PRODUCE_PATCH, new=AsyncMock(return_value=[("/tmp/x.mp3", "c")])) as prod,
    ):
        asyncio.run(plugin.on_decorating_result(event))

    assert prod.await_count == 0, "hold=0 must not generate anything inline"
    assert ctx.send_message.await_count == 0
    assert [c.text for c in result.chain if isinstance(c, Plain)] == ["hello there"]


def test_hold_requires_the_final_message():
    plugin, ctx = build_plugin(
        {"enable_llm_voice_tool": True, "hold_text_for_voice_timeout": 5.0}
    )
    ctx.get_using_tts_provider = MagicMock(return_value=MagicMock())
    event, result = _event_with("hello there")
    event.set_extra("_tvls_voice_requested", True)
    # no _tvls_final_seen: an intermediate step, must never be held

    with (
        patch(TTS_PATCH_VU, new=AsyncMock(return_value=True)),
        patch(PRODUCE_PATCH, new=AsyncMock(return_value=[("/tmp/x.mp3", "c")])) as prod,
    ):
        asyncio.run(plugin.on_decorating_result(event))

    assert prod.await_count == 0
    assert ctx.send_message.await_count == 0
    assert [c.text for c in result.chain if isinstance(c, Plain)] == ["hello there"]


def test_hold_requires_that_nothing_was_shipped_yet():
    plugin, ctx = build_plugin(
        {"enable_llm_voice_tool": True, "hold_text_for_voice_timeout": 5.0}
    )
    ctx.get_using_tts_provider = MagicMock(return_value=MagicMock())
    event, result = _hold_event()
    event.set_extra("_tvls_pipeline_delivered", ["an earlier bubble"])

    with (
        patch(TTS_PATCH_VU, new=AsyncMock(return_value=True)),
        patch(PRODUCE_PATCH, new=AsyncMock(return_value=[("/tmp/x.mp3", "c")])) as prod,
    ):
        asyncio.run(plugin.on_decorating_result(event))

    assert prod.await_count == 0, "a partially shipped turn must never be held"
    assert ctx.send_message.await_count == 0
    assert [c.text for c in result.chain if isinstance(c, Plain)] == ["hello there"]


# ── every chunk is attached to the one message, never sent separately ──


def test_hold_attaches_every_chunk_and_sends_nothing():
    plugin, ctx = build_plugin(
        {"enable_llm_voice_tool": True, "hold_text_for_voice_timeout": 5.0}
    )
    first, second = _temp_audio(), _temp_audio()
    ctx.get_using_tts_provider = MagicMock(return_value=MagicMock())
    event, result = _hold_event()

    with (
        patch(TTS_PATCH_VU, new=AsyncMock(return_value=True)),
        patch(PRODUCE_PATCH, new=AsyncMock(return_value=[(first, "a"), (second, "b")])),
    ):
        asyncio.run(plugin.on_decorating_result(event))

    records = [c for c in result.chain if isinstance(c, Record)]
    assert [r.file for r in records] == [first, second]
    assert ctx.send_message.await_count == 0
    assert {first, second} <= set(event._tracked)


def test_timeout_drops_the_voice_without_a_second_generation():
    """A timeout ships the text and does not re-run translate + TTS."""
    plugin, ctx = build_plugin(
        {"enable_llm_voice_tool": True, "hold_text_for_voice_timeout": 0.05}
    )
    audio = _temp_audio()
    tts = MagicMock()
    tts.get_audio = AsyncMock(return_value=audio)
    ctx.get_using_tts_provider = MagicMock(return_value=tts)
    event, result = _hold_event()

    calls = {"n": 0}

    async def slow_first(*args, **kwargs):
        calls["n"] += 1
        await asyncio.sleep(5)
        return [(audio, "chunk")]

    with (
        patch(TTS_PATCH_VU, new=AsyncMock(return_value=True)),
        patch(PRODUCE_PATCH, new=slow_first),
    ):
        asyncio.run(plugin.on_decorating_result(event))
        assert ctx.send_message.await_count == 0, "timeout must not send inline"
        assert event.get_extra("_tvls_deferred_voice_sent") is True, (
            "a timeout must consume the request"
        )

        # The pipeline ships the text; the turn-end service must NOT retry.
        event.set_extra("_tvls_pipeline_delivered", ["hello there"])
        result2 = MockResult()
        result2.chain.append(Plain("hello there"))
        event.set_result(result2)

        async def run():
            await plugin.after_message_sent(event)
            await asyncio.sleep(0.3)

        asyncio.run(run())

    assert calls["n"] == 1, (
        f"the timeout fallback must not regenerate (got {calls['n']} calls)"
    )
    assert ctx.send_message.await_count == 0, "the voice is dropped on timeout"


def test_reset_turn_state_warns_about_a_dangling_request():
    plugin, ctx = build_plugin({"enable_llm_voice_tool": True})
    event = MockEvent()
    event.set_extra("_tvls_voice_requested", True)
    event.set_extra("_tvls_pipeline_delivered", ["stale"])
    fake_logger = MagicMock()
    req = MagicMock(contexts=None, conversation=None)

    with patch(LOGGER_PATCH, new=fake_logger):
        asyncio.run(plugin.on_llm_request(event, req))

    assert fake_logger.warning.called, "a dangling request must be surfaced"
    assert event.get_extra("_tvls_voice_requested") is None
    assert event.get_extra("_tvls_pipeline_delivered") is None


def test_pipeline_delivered_text_ignores_send_message_to_user_when_present():
    plugin, _ = build_plugin({"enable_llm_voice_tool": True})
    event = MockEvent()
    event.set_extra("_tvls_pipeline_delivered", ["shipped reply"])
    event.set_extra(
        "_send_message_to_user_current_session_plain_texts", ["tool message"]
    )

    assert plugin.delivered_voice_text(event) == "shipped reply", (
        "the two sources must never be concatenated"
    )


def test_pipeline_delivered_text_falls_back_to_send_message_to_user():
    plugin, _ = build_plugin({"enable_llm_voice_tool": True})
    event = MockEvent()
    event.set_extra(
        "_send_message_to_user_current_session_plain_texts", ["tool message"]
    )

    assert plugin.delivered_voice_text(event) == "tool message"


def test_no_clear_extra_with_argument_anywhere():
    pattern = re.compile(r"clear_extra\s*\(\s*[^)\s]")
    offenders = []
    # Production code only: tests contain mock `clear_extra` definitions and
    # the generated v1.8.0 reference must keep its historical code.
    for path in PLUGIN_DIR.rglob("*.py"):
        rel = path.relative_to(PLUGIN_DIR)
        if rel.parts[0] == "tests" or path.name == "_ref_main_v180.py":
            continue
        if "__pycache__" in path.parts:
            continue
        if pattern.search(path.read_text(encoding="utf-8")):
            offenders.append(str(rel))
    assert not offenders, f"clear_extra(key) raises TypeError in AstrBot: {offenders}"


# ── streaming ───────────────────────────────────────────────────────


def test_streaming_path():
    plugin, ctx = build_plugin()
    audio = _temp_audio()
    tts = MagicMock()
    tts.get_audio = AsyncMock(return_value=audio)
    ctx.get_using_tts_provider = MagicMock(return_value=tts)

    event = MockEvent()
    plugin._streaming_texts[event.unified_msg_origin] = "hello world"

    with patch(TTS_PATCH_VU, new=AsyncMock(return_value=True)):
        asyncio.run(
            voice_utils.send_streaming_follow_up(
                ctx,
                plugin.config,
                event,
                event.unified_msg_origin,
                plugin._streaming_texts,
                plugin._filter_patterns,
                plugin._tts_semaphore,
            )
        )

    ctx.send_message.assert_awaited_once()
    chain = ctx.send_message.call_args[0][1]
    assert isinstance(chain.chain[0], Record) and chain.chain[0].file == audio
    assert audio in event._tracked, "streaming audio must be tracked on the event"
    assert event.get_extra("_tvls_deferred_voice_sent") is True, (
        "a successful streaming voice must consume the turn's request"
    )


def test_streaming_follow_up_skipped_when_stream_failed():
    plugin, ctx = build_plugin({"enable_llm_voice_tool": True})
    ctx.get_using_tts_provider = MagicMock(return_value=MagicMock())
    event = MockEvent()
    plugin._streaming_texts[event.unified_msg_origin] = "hello world"
    fake_logger = MagicMock()

    with (
        patch(TTS_PATCH_VU, new=AsyncMock(return_value=True)),
        patch(
            "astrbot_plugin_text_voice_lang_split.voice_utils.logger", new=fake_logger
        ),
    ):
        asyncio.run(
            voice_utils.send_streaming_follow_up(
                ctx,
                plugin.config,
                event,
                event.unified_msg_origin,
                plugin._streaming_texts,
                plugin._filter_patterns,
                plugin._tts_semaphore,
                stream_ok=False,
            )
        )

    assert ctx.send_message.await_count == 0, (
        "a failed stream means the user never saw the text"
    )
    assert fake_logger.warning.called


def test_streaming_wrapper_calls_follow_up():
    plugin, ctx = build_plugin()
    audio = _temp_audio()
    tts = MagicMock()
    tts.get_audio = AsyncMock(return_value=audio)
    ctx.get_using_tts_provider = MagicMock(return_value=tts)

    event = MockEvent()
    plugin._streaming_texts[event.unified_msg_origin] = "hello world"

    async def fake_stream():
        yield None

    with patch(TTS_PATCH_VU, new=AsyncMock(return_value=True)):

        async def run():
            await plugin.on_llm_request(
                event, MagicMock(contexts=None, conversation=None)
            )
            await event.send_streaming(fake_stream(), use_fallback=False)

        asyncio.run(run())

    ctx.send_message.assert_awaited_once(), "patched wrapper must send follow-up voice"


# ── deferred send lifecycle ─────────────────────────────────────────


def test_deferred_voice_path_releases_temp():
    plugin, ctx = build_plugin({"enable_llm_voice_tool": True})
    audio = _temp_audio()
    tts = MagicMock()
    tts.get_audio = AsyncMock(return_value=audio)
    ctx.get_using_tts_provider = MagicMock(return_value=tts)

    event, _ = _event_with("hello world")
    event.set_extra("_tvls_voice_requested", True)
    event.set_extra("_tvls_final_seen", True)

    with patch(TTS_PATCH_VU, new=AsyncMock(return_value=True)):

        async def run():
            await plugin.after_message_sent(event)
            await asyncio.sleep(0.3)

        asyncio.run(run())

    ctx.send_message.assert_awaited_once()
    chain = ctx.send_message.call_args[0][1]
    assert isinstance(chain.chain[0], Record) and chain.chain[0].file == audio
    assert event.get_extra("_tvls_deferred_voice_sent") is True
    assert not os.path.exists(audio), "deferred audio must be released after send"
    assert audio not in plugin._temp_manager.tracked()


def test_deferred_voice_send_failure_still_releases():
    plugin, ctx = build_plugin({"enable_llm_voice_tool": True})
    audio = _temp_audio()
    tts = MagicMock()
    tts.get_audio = AsyncMock(return_value=audio)
    ctx.get_using_tts_provider = MagicMock(return_value=tts)
    ctx.send_message = AsyncMock(side_effect=RuntimeError("send failed"))

    event, _ = _event_with("hello world")
    event.set_extra("_tvls_voice_requested", True)
    event.set_extra("_tvls_final_seen", True)

    with patch(TTS_PATCH_VU, new=AsyncMock(return_value=True)):

        async def run():
            await plugin.after_message_sent(event)
            await asyncio.sleep(0.3)

        asyncio.run(run())

    assert not os.path.exists(audio), (
        "temp file must be released even when send fails (finally)"
    )
    assert audio not in plugin._temp_manager.tracked()


def test_non_streaming_split_multiple_records():
    plugin, ctx = build_plugin(
        {"split_tts_by_sentence": True, "tts_split_max_chars": 200}
    )
    resp = MagicMock()
    resp.completion_text = "Sentence one. Sentence two."
    ctx.llm_generate = AsyncMock(return_value=resp)
    tts = MagicMock()
    tts.get_audio = AsyncMock(side_effect=lambda _: _temp_audio())
    ctx.get_using_tts_provider = MagicMock(return_value=tts)

    event, result = _event_with("hello world")

    with patch(TTS_PATCH_VU, new=AsyncMock(return_value=True)):
        asyncio.run(plugin.on_decorating_result(event))

    records = [c for c in result.chain if isinstance(c, Record)]
    assert len(records) == 2, (
        f"split mode must append one Record per sentence: {records}"
    )
    assert all(r.file for r in records)
    assert all(p in event._tracked for p in (r.file for r in records)), (
        "every chunk audio must be tracked on the event"
    )


def test_streaming_split_sends_multiple_chains():
    plugin, ctx = build_plugin(
        {
            "split_tts_by_sentence": True,
            "tts_split_max_chars": 200,
        }
    )
    resp = MagicMock()
    resp.completion_text = "Sentence one. Sentence two."
    ctx.llm_generate = AsyncMock(return_value=resp)
    tts = MagicMock()
    tts.get_audio = AsyncMock(side_effect=lambda _: _temp_audio())
    ctx.get_using_tts_provider = MagicMock(return_value=tts)

    event = MockEvent()
    plugin._streaming_texts[event.unified_msg_origin] = "hello world"

    with patch(TTS_PATCH_VU, new=AsyncMock(return_value=True)):
        asyncio.run(
            voice_utils.send_streaming_follow_up(
                ctx,
                plugin.config,
                event,
                event.unified_msg_origin,
                plugin._streaming_texts,
                plugin._filter_patterns,
                plugin._tts_semaphore,
            )
        )

    assert ctx.send_message.await_count == 2, (
        f"split mode must send one chain per sentence, got {ctx.send_message.await_count}"
    )


def test_deferred_split_releases_all_temp_files():
    plugin, ctx = build_plugin(
        {
            "enable_llm_voice_tool": True,
            "split_tts_by_sentence": True,
            "tts_split_max_chars": 200,
        }
    )
    resp = MagicMock()
    resp.completion_text = "Sentence one. Sentence two."
    ctx.llm_generate = AsyncMock(return_value=resp)
    audios = [_temp_audio(), _temp_audio()]
    tts = MagicMock()
    tts.get_audio = AsyncMock(side_effect=audios)
    ctx.get_using_tts_provider = MagicMock(return_value=tts)

    event, _ = _event_with("hello world")
    event.set_extra("_tvls_voice_requested", True)
    event.set_extra("_tvls_final_seen", True)

    with patch(TTS_PATCH_VU, new=AsyncMock(return_value=True)):

        async def run():
            await plugin.after_message_sent(event)
            await asyncio.sleep(0.3)

        asyncio.run(run())

    assert ctx.send_message.await_count == 2
    assert all(not os.path.exists(p) for p in audios), (
        "every split chunk audio must be released after send"
    )
    assert all(p not in plugin._temp_manager.tracked() for p in audios)


# ── helpers ─────────────────────────────────────────────────────────


def _translation(text):
    resp = MagicMock()
    resp.completion_text = text
    return resp


def _echo_translation(kwargs):
    """Return the prompt's source text, so the voiced chunk is the input."""
    prompt = kwargs.get("prompt", "") or ""
    marker = "Source text:"
    idx = prompt.rfind(marker)
    return _translation(prompt[idx + len(marker) :].strip() if idx >= 0 else prompt)


def _llm_response(text):
    resp = MagicMock()
    resp.completion_text = text
    resp.result_chain = None
    return resp


_BENIGN_EMPTY_OUTPUT = (
    "LLM 响应错误: All chat models failed: EmptyModelOutputError: OpenAI "
    "completion has no usable output. response_id=msg_01, finish_reason=stop"
)
_REAL_LLM_ERROR = (
    "LLM 响应错误: All chat models failed: APITimeoutError: Request timed out."
)


def _streaming_event():
    """A MockEvent whose (not yet patched) send_streaming records every chain."""
    event = MockEvent()
    seen: list = []

    async def _recording_send(stream, *args, **kwargs):
        async for chain in stream:
            seen.append(chain.get_plain_text())

    event.send_streaming = _recording_send
    return event, seen


def _install_stream_filter(plugin, event):
    """Run the real on_llm_request hook so the send_streaming wrapper is live."""
    req = MagicMock()
    req.system_prompt = ""
    req.contexts = []
    with patch.object(
        TextVoiceLangSplit,
        "_capture_translation_context",
        new=AsyncMock(return_value=None),
    ):
        asyncio.run(plugin.on_llm_request(event, req))


def test_streaming_drops_the_reply_the_model_emits_twice():
    """Text before the tool + the same text after it = one copy only."""
    plugin, _ctx = build_plugin({"enable_llm_voice_tool": True})
    event, seen = _streaming_event()
    _install_stream_filter(plugin, event)

    async def _stream():
        yield MessageChain().message("主人听得到吗，")
        yield MessageChain().message("Nova一直在乖乖陪着你呢喵~")
        event.set_extra("_tvls_voice_requested", True)
        yield MessageChain().message("主人听得到吗，")
        yield MessageChain().message("Nova一直在乖乖陪着你呢喵~")

    follow_up = AsyncMock()
    with patch.object(voice_utils, "send_streaming_follow_up", new=follow_up):
        asyncio.run(event.send_streaming(_stream()))

    assert seen == ["主人听得到吗，", "Nova一直在乖乖陪着你呢喵~"], seen
    streaming_texts = follow_up.await_args.args[4]
    assert (
        streaming_texts.get(event.unified_msg_origin)
        == "主人听得到吗，Nova一直在乖乖陪着你呢喵~"
    )


def test_streaming_keeps_genuinely_new_text_after_the_voice_tool():
    plugin, _ctx = build_plugin({"enable_llm_voice_tool": True})
    event, seen = _streaming_event()
    _install_stream_filter(plugin, event)

    async def _stream():
        yield MessageChain().message("主人听得到吗喵~")
        event.set_extra("_tvls_voice_requested", True)
        yield MessageChain().message("对了，主人别忘了喝水喵~")

    with patch.object(voice_utils, "send_streaming_follow_up", new=AsyncMock()):
        asyncio.run(event.send_streaming(_stream()))

    assert seen == ["主人听得到吗喵~", "对了，主人别忘了喝水喵~"], seen


def test_streaming_drops_the_benign_empty_output_error():
    plugin, _ctx = build_plugin({"enable_llm_voice_tool": True})
    event, seen = _streaming_event()
    _install_stream_filter(plugin, event)
    event.set_extra("_tvls_voice_requested", True)

    async def _stream():
        yield MessageChain().message("主人晚上好喵~")
        yield MessageChain().message(_BENIGN_EMPTY_OUTPUT)

    follow_up = AsyncMock()
    with patch.object(voice_utils, "send_streaming_follow_up", new=follow_up):
        asyncio.run(event.send_streaming(_stream()))

    assert seen == ["主人晚上好喵~"], seen
    assert follow_up.await_count == 1
    # The voice path must speak what the user read, not the error text.
    streaming_texts = follow_up.await_args.args[4]
    assert streaming_texts.get(event.unified_msg_origin) == "主人晚上好喵~"


def test_streaming_keeps_real_llm_errors_visible():
    plugin, _ctx = build_plugin({"enable_llm_voice_tool": True})
    event, seen = _streaming_event()
    _install_stream_filter(plugin, event)

    async def _stream():
        yield MessageChain().message("主人晚上好喵~")
        yield MessageChain().message(_REAL_LLM_ERROR)

    follow_up = AsyncMock()
    with patch.object(voice_utils, "send_streaming_follow_up", new=follow_up):
        asyncio.run(event.send_streaming(_stream()))

    assert len(seen) == 2, seen
    assert "APITimeoutError" in seen[1], seen
    streaming_texts = follow_up.await_args.args[4]
    assert streaming_texts.get(event.unified_msg_origin) is None


def test_streaming_keeps_the_benign_tail_when_no_voice_was_requested():
    """P0-2 gate (2): no voice request ⇒ the tail is not ours to drop."""
    plugin, _ctx = build_plugin({"enable_llm_voice_tool": True})
    event, seen = _streaming_event()
    _install_stream_filter(plugin, event)
    # Deliberately no `_tvls_voice_requested` extra.

    async def _stream():
        yield MessageChain().message("主人晚上好喵~")
        yield MessageChain().message(_BENIGN_EMPTY_OUTPUT)

    with patch.object(voice_utils, "send_streaming_follow_up", new=AsyncMock()):
        asyncio.run(event.send_streaming(_stream()))

    assert len(seen) == 2, seen
    assert "EmptyModelOutputError" in seen[1], seen


def test_streaming_keeps_the_benign_tail_on_a_cold_turn():
    """P0-2 gate (3): nothing delivered yet ⇒ a silent turn must be visible."""
    plugin, _ctx = build_plugin({"enable_llm_voice_tool": True})
    event, seen = _streaming_event()
    _install_stream_filter(plugin, event)
    event.set_extra("_tvls_voice_requested", True)

    async def _stream():
        yield MessageChain().message(_BENIGN_EMPTY_OUTPUT)

    with patch.object(voice_utils, "send_streaming_follow_up", new=AsyncMock()):
        asyncio.run(event.send_streaming(_stream()))

    assert seen == [_BENIGN_EMPTY_OUTPUT], seen


def test_streaming_keeps_a_body_plus_tail_in_one_chain():
    """P0-2 shape guard: a chain carrying the reply must never be dropped."""
    plugin, _ctx = build_plugin({"enable_llm_voice_tool": True})
    event, seen = _streaming_event()
    _install_stream_filter(plugin, event)
    event.set_extra("_tvls_voice_requested", True)
    mixed = f"主人晚上好喵~{_BENIGN_EMPTY_OUTPUT}"

    async def _stream():
        yield MessageChain().message("主人晚上好喵~")
        yield MessageChain().message(mixed)

    with patch.object(voice_utils, "send_streaming_follow_up", new=AsyncMock()):
        asyncio.run(event.send_streaming(_stream()))

    assert len(seen) == 2, seen
    assert seen[1] == mixed, seen


def test_streaming_drop_warns_with_the_dropped_text():
    """P0-2 diagnostics: the operator must be able to tell why it vanished."""
    plugin, _ctx = build_plugin({"enable_llm_voice_tool": True})
    event, seen = _streaming_event()
    _install_stream_filter(plugin, event)
    event.set_extra("_tvls_voice_requested", True)

    async def _stream():
        yield MessageChain().message("主人晚上好喵~")
        yield MessageChain().message(_BENIGN_EMPTY_OUTPUT)

    fake_logger = MagicMock()
    with (
        patch.object(voice_utils, "send_streaming_follow_up", new=AsyncMock()),
        patch(LOGGER_PATCH, new=fake_logger),
    ):
        asyncio.run(event.send_streaming(_stream()))

    dropped = [
        str(call.args[0])
        for call in fake_logger.warning.call_args_list
        if call.args and "empty model output" in str(call.args[0])
    ]
    assert dropped, fake_logger.warning.call_args_list
    assert "EmptyModelOutputError" in dropped[-1], dropped
    assert event.unified_msg_origin in dropped[-1], dropped


# ── non-streaming seam (`on_decorating_result`) ─────────────────────
#
# The tests above drive the streaming wrapper. This is the other call site of
# the same gate — the only seam for `stream_to_general` platforms
# (`internal.py:302-305`, `:429-439`) — exercised through the real
# `@filter.on_decorating_result` handler, not through a copy of its logic.


def _decorate(plugin, event, text, *, delivered=None, requested=False):
    """Run the real `on_decorating_result` over a single-plain text result."""
    if requested:
        event.set_extra("_tvls_voice_requested", True)
    if delivered is not None:
        event.set_extra("_tvls_pipeline_delivered", delivered)
    result = MessageEventResult()
    result.chain = MessageChain().message(text).chain
    result.result_content_type = ResultContentType.LLM_RESULT
    event.set_result(result)
    asyncio.run(plugin.on_decorating_result(event))
    return event.get_result()


def test_non_streaming_clears_a_benign_tail_after_a_delivery():
    plugin, _ctx = build_plugin({"enable_llm_voice_tool": True})
    event = MockEvent()
    with patch(LOGGER_PATCH, new=MagicMock()):
        remaining = _decorate(
            plugin, event, _BENIGN_EMPTY_OUTPUT, delivered=["主人晚上好喵~"], requested=True
        )
    assert remaining is None, "the benign tail must be dropped"


def test_non_streaming_keeps_a_real_failure_after_a_delivery():
    plugin, _ctx = build_plugin({"enable_llm_voice_tool": True})
    event = MockEvent()
    remaining = _decorate(
        plugin, event, _REAL_LLM_ERROR, delivered=["主人晚上好喵~"], requested=True
    )
    assert remaining is not None, "a real failure must stay visible"
    assert "APITimeoutError" in remaining.get_plain_text()


def test_non_streaming_keeps_a_benign_tail_on_a_cold_turn():
    plugin, _ctx = build_plugin({"enable_llm_voice_tool": True})
    event = MockEvent()
    remaining = _decorate(plugin, event, _BENIGN_EMPTY_OUTPUT, requested=True)
    assert remaining is not None, "a silent turn must stay diagnosable"


def test_non_streaming_keeps_a_benign_tail_without_a_voice_request():
    plugin, _ctx = build_plugin({"enable_llm_voice_tool": True})
    event = MockEvent()
    remaining = _decorate(plugin, event, _BENIGN_EMPTY_OUTPUT, delivered=["主人晚上好喵~"])
    assert remaining is not None, "no voice request => not ours to drop"


def test_non_streaming_keeps_a_body_plus_tail_in_one_chain():
    plugin, _ctx = build_plugin({"enable_llm_voice_tool": True})
    event = MockEvent()
    mixed = f"主人晚上好喵~{_BENIGN_EMPTY_OUTPUT}"
    remaining = _decorate(plugin, event, mixed, delivered=["主人晚上好喵~"], requested=True)
    assert remaining is not None, "a chain carrying the reply must never be dropped"
    assert remaining.get_plain_text() == mixed


def test_non_streaming_ignores_a_non_list_delivered_extra():
    """The read guard: a bare string must not fake 'body already delivered'."""
    plugin, _ctx = build_plugin({"enable_llm_voice_tool": True})
    event = MockEvent()
    remaining = _decorate(
        plugin, event, _BENIGN_EMPTY_OUTPUT, delivered="body", requested=True
    )
    assert remaining is not None, "a str extra must not satisfy the delivery gate"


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
        except AssertionError as e:
            failed += 1
            print(f"  FAIL  {name}: {e}")
        except Exception as e:
            failed += 1
            print(f"  ERROR {name}: {type(e).__name__}: {e}")
    print(f"\nSmoke: {total - failed}/{total} passed, {failed} failures")
    raise SystemExit(1 if failed else 0)
