"""v1.10.0 feature tests: /tvls toggle (4.2) + sentence-split TTS (4.4).

REAL layer (requires AstrBot venv). Run:
& "D:\\AstrBotLauncher-0.1.5.5\\AstrBot\\venv\\Scripts\\python.exe" tests\\test_split_and_toggle.py
"""

import asyncio
import os
import sys
import tempfile
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, r"D:\AstrBotLauncher-0.1.5.5\AstrBot")
sys.path.insert(0, r"D:\AstrBotLauncher-0.1.5.5\AstrBot\data\plugins")

from astrbot.core.message.components import Plain, Record  # noqa: E402
from astrbot_plugin_text_voice_lang_split import text_utils, voice_utils  # noqa: E402
from astrbot_plugin_text_voice_lang_split.main import TextVoiceLangSplit  # noqa: E402

# ── 4.4 split_sentences ─────────────────────────────────────────────────


def test_split_cjk_sentences():
    text = "你好。今天天气不错！我们出去玩吧？"
    assert text_utils.split_sentences(text, 200) == [
        "你好。",
        "今天天气不错！",
        "我们出去玩吧？",
    ]


def test_split_english_sentences():
    text = "Hello. How are you? Fine!"
    assert text_utils.split_sentences(text, 200) == ["Hello.", "How are you?", "Fine!"]


def test_split_single_short_sentence_unchanged():
    text = "こんにちは。"
    assert text_utils.split_sentences(text, 200) == [text]


def test_split_short_sentences_unchanged():
    text = "aaaa。bbbb。cccc。"
    assert text_utils.split_sentences(text, 9) == ["aaaa。", "bbbb。", "cccc。"]


def test_split_hard_break_prefers_space():
    text = "word word word word"
    assert text_utils.split_sentences(text, 10) == ["word word", "word word"]


def test_split_no_cap_zero():
    text = "aaaa。bbbb。cccc。"
    assert text_utils.split_sentences(text, 0) == ["aaaa。", "bbbb。", "cccc。"]


def test_split_merge_decimal_fragment():
    text = "The value is 3.14, ok?"
    chunks = text_utils.split_sentences(text, 200)
    assert chunks == [text], f"short fragments must merge back: {chunks}"


def test_split_empty_input():
    assert text_utils.split_sentences("", 200) == []
    assert text_utils.split_sentences("   ", 200) == []


def test_split_newline_boundary():
    text = "第一句。\n第二句！"
    assert text_utils.split_sentences(text, 200) == ["第一句。", "第二句！"]


# ── 4.5 paired inline tag protection (Drama 3 word-level tags) ──────────


def test_split_keeps_tag_inside_one_sentence():
    """A tag opened and closed inside one sentence must stay intact."""
    text = "I am fine. Really. <whisper>Go on without me.</whisper>"
    assert text_utils.split_sentences(text, 200) == [
        "I am fine.",
        "Really.",
        "<whisper>Go on without me.</whisper>",
    ]


def test_split_does_not_break_inside_tag_across_sentences():
    """A tag spanning a sentence end must stay in one chunk."""
    text = "<whisper>I am fine. Really.</whisper> Go on."
    chunks = text_utils.split_sentences(text, 200)
    tagged = [c for c in chunks if "whisper" in c]
    assert len(tagged) == 1, f"tag was split across chunks: {chunks}"
    assert tagged[0].count("<whisper>") == tagged[0].count("</whisper>"), (
        f"unbalanced tag in chunk: {tagged[0]!r}"
    )
    assert "Really." in tagged[0], f"sentences inside the tag were cut: {chunks}"
    assert "".join(chunks).replace(" ", "") == text.replace(" ", ""), (
        f"split lost or reordered text: {chunks}"
    )


def test_split_hard_break_avoids_tag_interior():
    """A hard break must not land inside a paired tag when a safe cut exists."""
    text = "word word <emphasis>important words here</emphasis> tail"
    chunks = text_utils.split_sentences(text, 40)
    assert chunks == ["word word <emphasis>important words here</emphasis>", "tail"], (
        f"expected the break after the closing tag: {chunks}"
    )
    for chunk in chunks:
        assert chunk.count("<emphasis>") == chunk.count("</emphasis>"), (
            f"hard break split the tag: {chunks}"
        )


def test_split_tag_longer_than_cap_is_best_effort():
    """A tag that cannot fit the cap still must not lose or reorder text."""
    text = "word word <emphasis>important words here</emphasis> tail"
    chunks = text_utils.split_sentences(text, 20)
    assert "".join(chunks).replace(" ", "") == text.replace(" ", ""), (
        f"text was lost or reordered: {chunks}"
    )
    assert chunks[0].strip(), f"empty leading chunk: {chunks}"


def test_split_unbalanced_tag_is_not_special_cased():
    """A lone opening tag (model error) must not hang or drop text."""
    text = "Hello. <whisper>never closed. Next."
    chunks = text_utils.split_sentences(text, 200)
    assert "".join(chunks).replace(" ", "").endswith("Next."), chunks


def test_split_tagless_text_unchanged_path():
    """Text without angle brackets must take the plain path exactly."""
    text = "Hello. How are you? Fine!"
    assert text_utils.split_sentences(text, 200) == ["Hello.", "How are you?", "Fine!"]


# ── 4.4 produce_voice_paths ─────────────────────────────────────────────


def _temp_audio():
    fd, path = tempfile.mkstemp(suffix=".mp3")
    os.close(fd)
    return path


class _Ctx:
    def __init__(self, llm_text="translated text"):
        self.calls = []
        self._llm_text = llm_text

    async def get_current_chat_provider_id(self, umo=None):
        return "p"

    async def llm_generate(self, *, chat_provider_id, prompt, system_prompt, **kw):
        self.calls.append(("llm", prompt))
        resp = MagicMock()
        resp.completion_text = self._llm_text
        return resp


class _Event:
    def __init__(self):
        self.unified_msg_origin = "t:g:1"

    def get_extra(self, key, default=None):
        return default


def _config(**overrides):
    base = {
        "voice_language": "Japanese",
        "translate_instructions": "",
        "emotion_intensity": "auto",
        "translate_provider": "",
        "translate_timeout": 30.0,
        "split_tts_by_sentence": False,
        "tts_split_max_chars": 200,
    }
    base.update(overrides)
    return base


def test_produce_split_off_single_path():
    ctx = _Ctx()
    path = _temp_audio()
    tts = MagicMock()
    tts.get_audio = AsyncMock(return_value=path)
    voice = asyncio.run(
        voice_utils.produce_voice_paths(
            ctx, _config(), _Event(), "hello world", tts, None
        )
    )
    assert voice == [(path, "translated text")]
    assert len(ctx.calls) == 1, "exactly one translation call"


def test_produce_split_on_multiple_paths():
    ctx = _Ctx(llm_text="あいさつ。今日は晴れです。")
    tts = MagicMock()
    tts.get_audio = AsyncMock(side_effect=lambda _: _temp_audio())
    voice = asyncio.run(
        voice_utils.produce_voice_paths(
            ctx,
            _config(split_tts_by_sentence=True),
            _Event(),
            "hello world",
            tts,
            None,
        )
    )
    assert len(voice) == 2, f"expected 2 chunks, got {voice}"
    assert voice[0][1] == "あいさつ。"
    assert voice[1][1] == "今日は晴れです。"
    assert len(ctx.calls) == 1, "one translation for all chunks"


def test_produce_partial_failure_cleans_files():
    ctx = _Ctx(llm_text="あいさつ。今日は晴れです。")
    first = _temp_audio()
    tts = MagicMock()
    tts.get_audio = AsyncMock(side_effect=[first, None])
    voice = asyncio.run(
        voice_utils.produce_voice_paths(
            ctx,
            _config(split_tts_by_sentence=True),
            _Event(),
            "hello world",
            tts,
            None,
        )
    )
    assert voice is None, "partial failure must return None"
    assert not os.path.exists(first), "already-generated file must be deleted"


def test_produce_semaphore_serializes():
    sem = asyncio.Semaphore(1)
    results = []

    async def run_one(_):
        path = _temp_audio()
        ctx = _Ctx()
        tts = MagicMock()
        tts.get_audio = AsyncMock(return_value=path)
        return await voice_utils.produce_voice_paths(
            ctx, _config(), _Event(), "x", tts, sem
        )

    async def main():
        results.extend(await asyncio.gather(*[run_one(i) for i in range(3)]))

    asyncio.run(main())
    assert len(results) == 3
    assert all(r is not None for r in results)


# ── 4.2 toggle helpers ──────────────────────────────────────────────────


def test_is_tvls_enabled_default_true():
    ev = _Event()
    with patch(
        "astrbot_plugin_text_voice_lang_split.voice_utils.sp.get_async",
        new=AsyncMock(return_value=None),
    ):
        assert asyncio.run(voice_utils.is_tvls_enabled(ev)) is True


def test_is_tvls_enabled_stored_value():
    ev = _Event()
    with patch(
        "astrbot_plugin_text_voice_lang_split.voice_utils.sp.get_async",
        new=AsyncMock(return_value=False),
    ):
        assert asyncio.run(voice_utils.is_tvls_enabled(ev)) is False


def test_is_tvls_enabled_fail_open_on_db_error():
    ev = _Event()
    with patch(
        "astrbot_plugin_text_voice_lang_split.voice_utils.sp.get_async",
        new=AsyncMock(side_effect=RuntimeError("db down")),
    ):
        assert asyncio.run(voice_utils.is_tvls_enabled(ev)) is True


def test_set_tvls_enabled_writes():
    ev = _Event()
    put = AsyncMock()
    with patch(
        "astrbot_plugin_text_voice_lang_split.voice_utils.sp.put_async", new=put
    ):
        assert asyncio.run(voice_utils.set_tvls_enabled(ev, False)) is True
        put.assert_awaited_once()
        assert put.call_args.kwargs["scope"] == "umo"
        assert put.call_args.kwargs["scope_id"] == ev.unified_msg_origin
        assert put.call_args.kwargs["key"] == "tvls_enabled"
        assert put.call_args.kwargs["value"] is False


def test_set_tvls_enabled_failure_reported():
    ev = _Event()
    with patch(
        "astrbot_plugin_text_voice_lang_split.voice_utils.sp.put_async",
        new=AsyncMock(side_effect=RuntimeError("db down")),
    ):
        assert asyncio.run(voice_utils.set_tvls_enabled(ev, True)) is False


# ── 4.2 gate behavior in on_decorating_result ───────────────────────────


class _MockResult:
    def __init__(self):
        self.chain = []
        self.result_content_type = None
        self.use_t2i_ = None

    def is_llm_result(self):
        return True


class _MockEvent:
    def __init__(self):
        self._extras = {}
        self._result = None
        self.unified_msg_origin = "t:g:1"

    def get_extra(self, key, default=None):
        return self._extras.get(key, default)

    def set_extra(self, key, value):
        self._extras[key] = value

    # Mirrors AstrMessageEvent.clear_extra(self): it takes no key argument.
    def clear_extra(self):
        self._extras.clear()

    def track_temporary_local_file(self, path):
        pass

    def set_result(self, result):
        self._result = result

    def get_result(self):
        return self._result

    def plain_result(self, text):
        return _PlainResult(text)


class _PlainResult:
    def __init__(self, text):
        self.message_str = text


def _bare_plugin():
    plugin = TextVoiceLangSplit.__new__(TextVoiceLangSplit)
    plugin.config = _config(enable_llm_voice_tool=False)
    plugin._filter_patterns = []
    plugin._streaming_texts = {}
    plugin._bg_tasks = set()
    plugin._terminated = False
    plugin._temp_manager = voice_utils.TempFileManager()
    plugin._tts_semaphore = None
    return plugin


def test_toggle_off_leaves_result_untouched():
    plugin = _bare_plugin()
    event = _MockEvent()
    result = _MockResult()
    result.chain.append(Plain("hello world"))
    event.set_result(result)

    with patch(
        "astrbot_plugin_text_voice_lang_split.voice_utils.is_tvls_enabled",
        new=AsyncMock(return_value=False),
    ):
        asyncio.run(plugin.on_decorating_result(event))

    assert result.result_content_type is None, "result must stay untouched"
    assert result.use_t2i_ is None
    assert not any(isinstance(c, Record) for c in result.chain)
    assert event.get_extra("_tvls_decorated", False) is False


def test_toggle_on_proceeds_to_voice():
    plugin = _bare_plugin()
    ctx = MagicMock()
    ctx.get_using_tts_provider = MagicMock(return_value=MagicMock())
    ctx.get_config = MagicMock(return_value={"provider_tts_settings": {"enable": True}})
    ctx.get_current_chat_provider_id = AsyncMock(return_value="p")
    resp = MagicMock()
    resp.completion_text = "こんにちは"
    ctx.llm_generate = AsyncMock(return_value=resp)
    plugin.context = ctx
    event = _MockEvent()
    result = _MockResult()
    result.chain.append(Plain("hello world"))
    event.set_result(result)

    with patch(
        "astrbot_plugin_text_voice_lang_split.voice_utils.is_tvls_enabled",
        new=AsyncMock(return_value=True),
    ), patch(
        "astrbot_plugin_text_voice_lang_split.voice_utils.session_tts_enabled",
        new=AsyncMock(return_value=True),
    ):
        asyncio.run(plugin.on_decorating_result(event))

    assert event.get_extra("_tvls_decorated", False) is True, (
        "toggle on must proceed past extraction"
    )


# ── 4.2 deferred race: toggle flipped off mid-flight ────────────────────


def test_deferred_voice_bails_when_toggled_off_mid_flight():
    plugin = _bare_plugin()
    plugin.config = _config(enable_llm_voice_tool=True)
    ctx = MagicMock()
    tts = MagicMock()
    tts.get_audio = AsyncMock(return_value=_temp_audio())
    ctx.get_using_tts_provider = MagicMock(return_value=tts)
    ctx.get_config = MagicMock(return_value={"provider_tts_settings": {"enable": True}})
    ctx.send_message = AsyncMock()
    plugin.context = ctx

    event = _MockEvent()
    event.set_extra("_tvls_voice_requested", True)
    event.set_extra("_tvls_pipeline_delivered", ["hello world"])
    event.set_extra("_tvls_final_seen", True)
    result = _MockResult()
    result.chain.append(Plain("already delivered"))
    event.set_result(result)

    with patch(
        "astrbot_plugin_text_voice_lang_split.voice_utils.is_tvls_enabled",
        new=AsyncMock(return_value=False),
    ), patch(
        "astrbot_plugin_text_voice_lang_split.voice_utils.session_tts_enabled",
        new=AsyncMock(return_value=True),
    ):

        async def run():
            await plugin.after_message_sent(event)
            await asyncio.sleep(0.2)

        asyncio.run(run())

    ctx.send_message.assert_not_awaited()
    assert event.get_extra("_tvls_deferred_voice_sent", False) is True, (
        "the request must be consumed exactly once even when the toggle says no"
    )


# ── 4.2 command handler ─────────────────────────────────────────────────


def test_tvls_command_handler_registered_with_admin_filter():
    from astrbot.core.star.filter.command import CommandFilter
    from astrbot.core.star.filter.permission import PermissionTypeFilter
    from astrbot.core.star.star_handler import star_handlers_registry

    handlers = [
        h
        for h in star_handlers_registry.get_handlers_by_event_type(
            __import__(
                "astrbot.core.star.star_handler", fromlist=["EventType"]
            ).EventType.AdapterMessageEvent,
            only_activated=False,
        )
        if h.handler_name == "tvls_command"
    ]
    assert handlers, "tvls_command must be registered"
    md = handlers[0]
    assert any(isinstance(f, CommandFilter) for f in md.event_filters)
    assert any(isinstance(f, PermissionTypeFilter) for f in md.event_filters), (
        "Admin PermissionTypeFilter must be attached"
    )


def _command_plugin():
    plugin = _bare_plugin()
    return plugin


def test_tvls_command_on():
    plugin = _command_plugin()
    event = _MockEvent()
    put = AsyncMock()
    with patch(
        "astrbot_plugin_text_voice_lang_split.voice_utils.sp.put_async", new=put
    ):
        result = asyncio.run(plugin.tvls_command(event, "on"))
    assert "已开启" in result.message_str
    assert put.call_args.kwargs["value"] is True


def test_tvls_command_off():
    plugin = _command_plugin()
    event = _MockEvent()
    put = AsyncMock()
    with patch(
        "astrbot_plugin_text_voice_lang_split.voice_utils.sp.put_async", new=put
    ):
        result = asyncio.run(plugin.tvls_command(event, "off"))
    assert "已关闭" in result.message_str
    assert put.call_args.kwargs["value"] is False


def test_tvls_command_unknown_shows_status():
    plugin = _command_plugin()
    event = _MockEvent()
    with patch(
        "astrbot_plugin_text_voice_lang_split.voice_utils.sp.get_async",
        new=AsyncMock(return_value=True),
    ):
        result = asyncio.run(plugin.tvls_command(event, "garbage"))
    assert "状态" in result.message_str and "开启" in result.message_str


def test_tvls_command_no_arg_shows_status():
    plugin = _command_plugin()
    event = _MockEvent()
    with patch(
        "astrbot_plugin_text_voice_lang_split.voice_utils.sp.get_async",
        new=AsyncMock(return_value=False),
    ):
        result = asyncio.run(plugin.tvls_command(event))
    assert "状态" in result.message_str and "关闭" in result.message_str


# ── 4.2 streaming toggle off pops accumulated text ──────────────────────


def test_streaming_toggle_off_pops_and_skips():
    plugin = _bare_plugin()
    ctx = MagicMock()
    ctx.send_message = AsyncMock()
    plugin.context = ctx
    event = _MockEvent()
    plugin._streaming_texts[event.unified_msg_origin] = "hello world"

    with patch(
        "astrbot_plugin_text_voice_lang_split.voice_utils.is_tvls_enabled",
        new=AsyncMock(return_value=False),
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
            )
        )

    ctx.send_message.assert_not_awaited()
    assert event.unified_msg_origin not in plugin._streaming_texts, (
        "accumulated text must be popped on toggle-off early return"
    )


if __name__ == "__main__":
    print("Testing v1.10.0 features (split + toggle, REAL layer)")
    failed = 0
    for name, func in list(globals().items()):
        if name.startswith("test_"):
            try:
                func()
                print(f"  PASS  {name}")
            except AssertionError as e:
                failed += 1
                print(f"  FAIL  {name}: {e}")
            except Exception as e:
                failed += 1
                print(f"  ERROR {name}: {e}")
    print(f"\nv1.10.0 failures: {failed}")
    raise SystemExit(1 if failed else 0)
