"""Tests for the production VoiceTool (`tvls_send_voice`) and the shared gate.

Everything here imports the plugin's real modules — no copied implementation —
so a regression in `tools/voice_tool.py` or `voice_utils.voice_gate_*` fails
this suite. Mocks mirror the real AstrBot signatures (`clear_extra(self)` takes
no key) and that is asserted, because a drifted mock previously hid a live
`TypeError` that disabled the whole deferred-voice path.

Run: & "D:\\AstrBotLauncher-0.1.5.5\\AstrBot\\venv\\Scripts\\python.exe" tests\\test_voice_tool.py
"""

import asyncio
import inspect
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, r"D:\AstrBotLauncher-0.1.5.5\AstrBot")
# The suite ships inside the plugin package. Putting the *package directory's*
# parent first means the modules imported below are the ones next to this file,
# not whatever copy happens to be installed live. Without this, editing the
# plugin under test silently has no effect on the result.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot.core.platform.astr_message_event import AstrMessageEvent  # noqa: E402
from astrbot_plugin_text_voice_lang_split import voice_utils  # noqa: E402
from astrbot_plugin_text_voice_lang_split.main import TextVoiceLangSplit  # noqa: E402
from astrbot_plugin_text_voice_lang_split.tools.voice_tool import (  # noqa: E402
    _ALREADY_REQUESTED,
    _QUEUED,
    _UNAVAILABLE,
    _UNAVAILABLE_TEXT,
    VoiceTool,
    build_description,
)

ENV_PATCH = "astrbot_plugin_text_voice_lang_split.voice_utils"
TTS_PATCH = (
    "astrbot_plugin_text_voice_lang_split.voice_utils.session_tts_enabled"
)
TOGGLE_PATCH = "astrbot_plugin_text_voice_lang_split.voice_utils.is_tvls_enabled"

# Imported, never copied: this suite must fail if the production text drifts.
_QUEUED_TEXT = _QUEUED

# v1.13.4 removed every "do not write anything else" imperative from the RESULT
# texts, because upstream providers turned that instruction into an empty
# completion. The tool DESCRIPTION still carries an equivalent ordering clause on
# purpose (see AGENTS.md), so both properties are asserted in the tests below.
_FORBIDDEN_RESULT_PHRASES = ("do not write anything else", "write nothing")


class MockEvent:
    """Mirrors AstrMessageEvent's extras API (note: clear_extra takes no key)."""

    def __init__(self):
        self._extras = {}
        self.unified_msg_origin = "test:group:1"

    def get_extra(self, key, default=None):
        return self._extras.get(key, default)

    def set_extra(self, key, value):
        self._extras[key] = value

    def clear_extra(self):
        self._extras.clear()


class MockConfig(dict):
    def get(self, key, default=None):
        return super().get(key, default)


def _config(**overrides):
    base = {
        "tts_concurrency": 2,
        "remove_patterns": [],
        "tts_max_chars": 0,
        "enable_llm_voice_tool": True,
        "voice_language": "Japanese",
        "translate_instructions": "",
        "emotion_intensity": "auto",
        "translate_provider": "",
        "translate_timeout": 30.0,
    }
    base.update(overrides)
    return MockConfig(base)


def _plugin(**overrides):
    ctx = MagicMock()
    ctx.add_llm_tools = MagicMock()
    ctx.get_using_tts_provider = MagicMock(return_value=MagicMock())
    ctx.get_config = MagicMock(
        return_value=MockConfig({"provider_tts_settings": {"enable": True}})
    )
    return TextVoiceLangSplit(ctx, _config(**overrides))


def _wrapper(event):
    return SimpleNamespace(context=SimpleNamespace(event=event))


def _call(tool, event, **kwargs):
    return asyncio.run(tool.call(_wrapper(event), **kwargs))


def _tool(plugin):
    return VoiceTool(plugin=plugin)


# ── tool description ────────────────────────────────────────────────


def test_description_includes_the_character_limit():
    desc = build_description(98)
    assert "98 characters" in desc, desc[:400]
    assert "HOW TO CALL THIS TOOL" in desc
    assert "Voice request recorded" not in desc


def test_description_without_a_limit_does_not_invent_one():
    desc = build_description(0)
    assert "no explicit character limit" in desc, desc[:400]
    assert "98 characters" not in desc


def test_description_keeps_the_emotion_taxonomy_and_never_promises_delivery():
    desc = build_description(98)
    assert len(desc) > 800
    assert "Suitable (call the tool)" in desc
    assert "Unsuitable (DO NOT call the tool)" in desc
    lowered = desc.lower()
    assert "will be sent" not in lowered, (
        "the description must not promise a voice: the tool runs before the reply exists"
    )
    assert "guidance, not a promise" in lowered
    assert "emoji" not in lowered, (
        "filter_text_for_tts does not strip emoji unless a pattern matches"
    )


def test_description_mentions_the_real_filters():
    desc = build_description(98).lower()
    for token in ("code", "url", "markdown", "bracketed", "removal patterns"):
        assert token in desc, f"missing filter description: {token}"


# ── signature parity (the bug that motivated the rewrite) ───────────


def _param_names(func):
    return list(inspect.signature(func).parameters)


def test_clear_extra_takes_no_key_in_astrbot():
    assert len(_param_names(AstrMessageEvent.clear_extra)) == 1, (
        "AstrMessageEvent.clear_extra(self) accepts no key; passing one raises TypeError"
    )


def test_mocks_mirror_the_real_signatures():
    assert _param_names(MockEvent.clear_extra) == _param_names(
        AstrMessageEvent.clear_extra
    )
    assert _param_names(MockEvent.set_extra) == ["self", "key", "value"]
    assert len(_param_names(AstrMessageEvent.set_extra)) == 3


# ── cap normalisation ───────────────────────────────────────────────


def test_coerce_max_chars_is_total():
    assert voice_utils.coerce_max_chars(98) == 98
    assert voice_utils.coerce_max_chars("42") == 42
    assert voice_utils.coerce_max_chars(3.7) == 3
    assert voice_utils.coerce_max_chars(-5) == 0
    assert voice_utils.coerce_max_chars("abc") == 0
    assert voice_utils.coerce_max_chars(None) == 0


# ── call() gate ─────────────────────────────────────────────────────


def test_call_records_a_request_without_promising_delivery():
    plugin = _plugin()
    tool = _tool(plugin)
    event = MockEvent()

    with patch(TTS_PATCH, new=AsyncMock(return_value=True)), patch(
        TOGGLE_PATCH, new=AsyncMock(return_value=True)
    ):
        result = _call(tool, event)

    assert event.get_extra("_tvls_voice_requested") is True
    assert result == _QUEUED_TEXT
    assert "will be sent" not in result.lower()


def test_call_is_idempotent_and_refuses_a_second_attempt():
    plugin = _plugin()
    tool = _tool(plugin)
    event = MockEvent()

    with patch(TTS_PATCH, new=AsyncMock(return_value=True)), patch(
        TOGGLE_PATCH, new=AsyncMock(return_value=True)
    ):
        _call(tool, event)
        second = _call(tool, event)

    assert "already requested" in second.lower()
    assert event.get_extra("_tvls_voice_requested") is True


def test_call_refuses_when_the_session_toggle_is_off():
    plugin = _plugin()
    tool = _tool(plugin)
    event = MockEvent()

    with patch(TTS_PATCH, new=AsyncMock(return_value=True)), patch(
        TOGGLE_PATCH, new=AsyncMock(return_value=False)
    ):
        result = _call(tool, event)

    assert "disabled" in result.lower()
    assert event.get_extra("_tvls_voice_requested") is None


def test_call_refuses_without_a_tts_provider():
    plugin = _plugin()
    plugin.context.get_using_tts_provider = MagicMock(return_value=None)
    tool = _tool(plugin)
    event = MockEvent()

    with patch(TTS_PATCH, new=AsyncMock(return_value=True)), patch(
        TOGGLE_PATCH, new=AsyncMock(return_value=True)
    ):
        result = _call(tool, event)

    assert "unavailable" in result.lower()
    assert event.get_extra("_tvls_voice_requested") is None


def test_call_refuses_when_global_tts_is_disabled():
    plugin = _plugin()
    plugin.context.get_config = MagicMock(
        return_value=MockConfig({"provider_tts_settings": {"enable": False}})
    )
    tool = _tool(plugin)
    event = MockEvent()

    with patch(TTS_PATCH, new=AsyncMock(return_value=True)), patch(
        TOGGLE_PATCH, new=AsyncMock(return_value=True)
    ):
        result = _call(tool, event)

    assert "unavailable" in result.lower()
    assert event.get_extra("_tvls_voice_requested") is None


def test_call_services_the_voice_when_text_was_already_delivered():
    """Streaming platforms send the text BEFORE the tool runs.

    qq_official prepares the stream while the model is still deciding; the tool
    call lands ~19 s later. `send_streaming_follow_up` has already finished and
    will never run again, so the only way this turn gets a voice is for the tool
    to service it. Refusing here is what produced "15 tool calls, 0 voices" on
    2026-12-03.
    """
    plugin = _plugin(tts_max_chars=999)
    tool = _tool(plugin)
    event = MockEvent()
    event.set_extra("_tvls_pipeline_delivered", ["麦克风测试成功喵~"])
    plugin._maybe_send_turn_voice = AsyncMock()

    with patch(TTS_PATCH, new=AsyncMock(return_value=True)), patch(
        TOGGLE_PATCH, new=AsyncMock(return_value=True)
    ):
        result = _call(tool, event)

    plugin._maybe_send_turn_voice.assert_awaited_once()
    assert "already delivered" in result
    assert "Write nothing further" in result


def test_call_sets_the_request_flag_before_servicing():
    """The service gate requires `_tvls_voice_requested`; it must be set first."""
    plugin = _plugin(tts_max_chars=999)
    tool = _tool(plugin)
    event = MockEvent()
    event.set_extra("_tvls_pipeline_delivered", ["短回复喵~"])
    seen_at_service = {}

    async def _capture(ev):
        seen_at_service["flag"] = ev.get_extra("_tvls_voice_requested")

    plugin._maybe_send_turn_voice = _capture

    with patch(TTS_PATCH, new=AsyncMock(return_value=True)), patch(
        TOGGLE_PATCH, new=AsyncMock(return_value=True)
    ):
        _call(tool, event)

    assert seen_at_service.get("flag") is True, (
        "_maybe_send_turn_voice returns early unless the request flag is set"
    )


def test_call_accepts_before_any_text_is_delivered():
    """The tool runs before the reply exists: silence is not a refusal reason."""
    plugin = _plugin(tts_max_chars=98)
    tool = _tool(plugin)
    event = MockEvent()

    with patch(TTS_PATCH, new=AsyncMock(return_value=True)), patch(
        TOGGLE_PATCH, new=AsyncMock(return_value=True)
    ):
        result = _call(tool, event, reason="tool-first turn")

    assert event.get_extra("_tvls_voice_requested") is True
    assert result == _QUEUED_TEXT


def test_call_refuses_safely_when_the_gate_raises():
    plugin = _plugin()
    tool = _tool(plugin)
    event = MockEvent()

    with patch(TOGGLE_PATCH, new=AsyncMock(side_effect=RuntimeError("boom"))):
        result = _call(tool, event)

    assert "unavailable" in result.lower()
    assert event.get_extra("_tvls_voice_requested") is None


# ── gate helpers exposed on the plugin ──────────────────────────────


def test_plugin_gate_helper_uses_the_shared_gate():
    plugin = _plugin(tts_max_chars=5)
    gate = plugin.voice_gate_for_text("this is far too long")
    assert gate.reason == voice_utils.VOICE_GATE_TOO_LONG
    assert gate.length == len("this is far too long")
    assert gate.max_chars == 5


def test_plugin_prefers_the_shipped_reply_over_tool_sent_text():
    plugin = _plugin()
    event = MockEvent()
    event.set_extra("_tvls_pipeline_delivered", ["reply"])
    event.set_extra("_send_message_to_user_current_session_plain_texts", ["tool"])
    assert plugin.delivered_voice_text(event) == "reply"


# ── v1.13.4: result texts must not order the model to stop writing ────


def test_no_result_text_forbids_further_writing():
    """The empty-completion trigger is the RESULT text, not the description."""
    for name, text in (
        ("_QUEUED", _QUEUED),
        ("_ALREADY_REQUESTED", _ALREADY_REQUESTED),
        ("_UNAVAILABLE", _UNAVAILABLE),
        ("_UNAVAILABLE_TEXT", _UNAVAILABLE_TEXT),
    ):
        lowered = text.lower()
        for phrase in _FORBIDDEN_RESULT_PHRASES:
            assert phrase not in lowered, f"{name} still says {phrase!r}: {text}"


def test_result_texts_still_withhold_promises_and_repeat_calls():
    """Removing the silence order must not remove the guard rails."""
    assert "do not promise a voice" in _UNAVAILABLE.lower()
    assert "do not promise a voice" in _UNAVAILABLE_TEXT.lower()
    assert "do not call this tool again" in _ALREADY_REQUESTED.lower()
    assert "do not call this tool again" in _UNAVAILABLE_TEXT.lower()
    # "The voice is coming" must never be promised by the accept path.
    assert "will be sent" not in _QUEUED.lower()


def test_queued_text_says_the_system_delivers_the_voice():
    """What replaced the order: how delivery actually works, promise-free."""
    assert "recorded" in _QUEUED.lower()
    assert "the system sends the voice" in _QUEUED.lower()
    # A promise would collide with the description's no-promise rule.
    lowered = _QUEUED.lower()
    assert "will be sent" not in lowered
    assert "will send" not in lowered
    assert "when it can" in lowered


def test_the_tool_description_uses_call_first_ordering():
    """The reply follows the tool call, because the pre-tool message duplicated.

    This replaces the v1.13.4 assertion that pinned "write first, then call".
    That ordering put the reply in the step that still had a tool call pending,
    so the framework always ran one more step; whichever way the model ended
    that step (text or silence) produced a second copy. Call-first puts the
    reply in the final, tool-free step instead.
    """
    description = build_description(98)
    # The template is hard-wrapped, so compare on normalized whitespace.
    flat = " ".join(description.split())
    assert "Call this tool ONCE, first, before you write anything" in flat
    assert "in the message that FOLLOWS the tool result" in flat
    # The old ordering must be gone, or the model gets both instructions.
    assert "Write your complete reply first" not in flat
    assert "After the tool result, output no further text" not in flat
    # ... and it must still forbid promising a voice.
    assert "Never tell the user a voice is coming" in flat
    assert "never apologise for a voice that was not sent" in flat.lower()


# ── runner ──────────────────────────────────────────────────────────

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
    print(f"\nVoiceTool: {total - failed}/{total} passed, {failed} failures")
    raise SystemExit(1 if failed else 0)
