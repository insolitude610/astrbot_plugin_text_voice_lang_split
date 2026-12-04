"""Tests for optional persona/context injection into the translation prompt.

Layer 1 (always available): the pure helpers in `context_utils.py` and the new
blocks in `prompts.py` — neither imports AstrBot, so plain `python` works.
Layer 2 (AstrBot venv only): the `on_llm_request` capture and the
`translate_text` wiring.

Run with the AstrBot venv:
& "D:\\AstrBotLauncher-0.1.5.5\\AstrBot\\venv\\Scripts\\python.exe" tests\\test_translation_context.py
"""

import asyncio
import json
import os
import sys
from types import SimpleNamespace

PLUGIN_DIR = (
    r"D:\AstrBotLauncher-0.1.5.5\AstrBot\data\plugins\astrbot_plugin_text_voice_lang_split"
)
SCHEMA_PATH = os.path.join(PLUGIN_DIR, "_conf_schema.json")

sys.path.insert(0, r"D:\AstrBotLauncher-0.1.5.5\AstrBot")
sys.path.insert(0, r"D:\AstrBotLauncher-0.1.5.5\AstrBot\data\plugins")

from astrbot_plugin_text_voice_lang_split import context_utils, prompts  # noqa: E402

try:
    from astrbot_plugin_text_voice_lang_split import main as plugin_main  # noqa: E402
    from astrbot_plugin_text_voice_lang_split import translate as plugin_translate  # noqa: E402

    USING_REAL = True
    REAL_ERROR = ""
except Exception as exc:  # noqa: BLE001
    USING_REAL = False
    REAL_ERROR = repr(exc)

LABEL = "REAL" if USING_REAL else "REF"
GUARD_NEEDLE = "background only: translate only the source text below"


# ── Fakes ────────────────────────────────────────────────────────────────


class FakeEvent:
    def __init__(self, extras=None):
        self.extras = dict(extras or {})
        self.unified_msg_origin = "test:group:1"

    def get_extra(self, key, default=None):
        return self.extras.get(key, default)

    def set_extra(self, key, value):
        self.extras[key] = value

    def get_platform_name(self):
        return "aiocqhttp"


class RecordingEvent(FakeEvent):
    def __init__(self, extras=None):
        super().__init__(extras)
        self.get_extra_calls = 0

    def get_extra(self, key, default=None):
        self.get_extra_calls += 1
        return super().get_extra(key, default)


class FakePersonaManager:
    def __init__(self, result):
        self._result = result
        self.calls = []

    async def resolve_selected_persona(self, **kwargs):
        self.calls.append(kwargs)
        return self._result


class OldSignaturePersonaManager:
    """Pre-`provider_settings` signature: probing must omit the kwarg."""

    def __init__(self):
        self.calls = []

    async def resolve_selected_persona(
        self, umo, conversation_persona_id, platform_name
    ):
        self.calls.append(
            {
                "umo": umo,
                "conversation_persona_id": conversation_persona_id,
                "platform_name": platform_name,
            }
        )
        return ("old", {"prompt": "旧版人格"}, None, False)


class RaisingPersonaManager:
    async def resolve_selected_persona(self, **kwargs):
        raise RuntimeError("resolver exploded")


def _rounds(count, size=20):
    messages = []
    for i in range(count):
        messages.append(("user", f"U{i}:" + "u" * size))
        messages.append(("assistant", f"A{i}:" + "a" * size))
    return messages


# ── 1. Config normalization (fail-closed) ────────────────────────────────


def test_normalize_context_mode_fail_closed():
    cases = {
        None: "off",
        "": "off",
        "   ": "off",
        "garbage": "off",
        "persona-context": "off",
        "PERSONA": "persona",
        " persona_context ": "persona_context",
        "OFF": "off",
        "Persona_Context": "persona_context",
        123: "off",
    }
    for value, expected in cases.items():
        assert context_utils.normalize_context_mode(value) == expected, value
    assert context_utils.DEFAULT_CONTEXT_MODE == "off"


def test_normalize_rounds():
    assert context_utils.normalize_rounds(None) == 5
    assert context_utils.normalize_rounds("") == 5
    assert context_utils.normalize_rounds("abc") == 5
    assert context_utils.normalize_rounds(0) == 5
    assert context_utils.normalize_rounds(-3) == 5
    assert context_utils.normalize_rounds(1) == 1
    assert context_utils.normalize_rounds("7") == 7
    assert context_utils.normalize_rounds(20) == 20
    assert context_utils.normalize_rounds(21) == 20
    assert context_utils.normalize_rounds(999) == context_utils.MAX_ROUNDS
    # Non-integral floats are malformed config values, not silent truncations.
    assert context_utils.normalize_rounds(3.9) == 5
    assert context_utils.normalize_rounds("3.9") == 5
    assert context_utils.normalize_rounds(3.0) == 3


def test_normalize_max_chars():
    assert context_utils.normalize_max_chars(None) == 2000
    assert context_utils.normalize_max_chars("abc") == 2000
    assert context_utils.normalize_max_chars(-1) == 2000
    assert context_utils.normalize_max_chars(0) == 0
    assert context_utils.normalize_max_chars("1234") == 1234
    # A tiny non-zero budget would only produce a mid-word fragment.
    assert context_utils.normalize_max_chars(3) == context_utils.MIN_CONTEXT_CHARS
    assert context_utils.normalize_max_chars(199) == context_utils.MIN_CONTEXT_CHARS
    assert context_utils.normalize_max_chars(200) == 200
    assert context_utils.normalize_max_chars(3.9) == 2000
    assert context_utils.normalize_max_chars(2000.0) == 2000


# ── 2. History extraction ────────────────────────────────────────────────


def test_extract_filters_roles_and_shapes():
    contexts = [
        {"role": "system", "content": "system prompt"},
        {"role": "tool", "content": "tool output"},
        {"role": "_checkpoint", "content": {"id": "c1"}},
        {"role": "user", "content": "  你好  "},
        {"role": "assistant", "content": None},
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "回复"},
                {"type": "image_url", "image_url": "http://example.com/a.png"},
            ],
        },
        {"role": "user", "content": ""},
        {"role": "user", "content": "   "},
        {"role": "user", "content": 123},
        "not-a-record",
        {"role": "user", "content": "开场白", "_no_save": True},
    ]
    assert context_utils.extract_recent_messages(contexts) == [
        ("user", "你好"),
        ("assistant", "回复"),
    ]


def test_extract_drops_records_without_text():
    contexts = [
        {"role": "assistant", "content": []},
        {"role": "assistant", "content": [{"type": "think", "think": "hmm"}]},
    ]
    assert context_utils.extract_recent_messages(contexts) == []


def test_extract_window_keeps_newest_entries():
    contexts = []
    for i in range(200):
        role = "user" if i % 2 == 0 else "assistant"
        contexts.append({"role": role, "content": f"m{i}"})
    messages = context_utils.extract_recent_messages(contexts)
    assert len(messages) == context_utils.MAX_SNAPSHOT_MESSAGES
    assert messages[-1] == ("assistant", "m199")
    assert messages[0] == ("user", "m120")


def test_extract_rejects_non_list_contexts():
    assert context_utils.extract_recent_messages(None) == []
    assert context_utils.extract_recent_messages("[]") == []
    assert context_utils.extract_recent_messages({"role": "user"}) == []


def test_tool_heavy_window_still_covers_five_rounds():
    contexts = []
    for i in range(60):
        contexts.append({"role": "user", "content": f"u{i}"})
        for _ in range(3):
            contexts.append({"role": "assistant", "content": None})
            contexts.append({"role": "tool", "content": "tool output"})
        contexts.append({"role": "assistant", "content": f"a{i}"})
    messages = context_utils.extract_recent_messages(contexts)
    assert len(messages) == context_utils.MAX_SNAPSHOT_MESSAGES
    selected = context_utils.select_recent_rounds(messages, 5)
    assert sum(1 for role, _ in selected if role == "user") == 5


# ── 3. Round selection / rendering / budget ──────────────────────────────


def test_select_recent_rounds_keeps_last_five_in_order():
    messages = _rounds(8)
    selected = context_utils.select_recent_rounds(messages, 5)
    assert len(selected) == 10
    assert selected[0] == messages[6]
    assert selected[-1] == messages[-1]
    assert [role for role, _ in selected] == ["user", "assistant"] * 5


def test_select_recent_rounds_fewer_available():
    messages = _rounds(2)
    assert context_utils.select_recent_rounds(messages, 5) == messages


def test_select_recent_rounds_multi_assistant_turn():
    messages = [
        ("user", "u1"),
        ("assistant", "a1"),
        ("assistant", "a1b"),
        ("user", "u2"),
        ("assistant", "a2"),
        ("user", "u3"),
        ("assistant", "a3"),
    ]
    assert context_utils.select_recent_rounds(messages, 2) == [
        ("user", "u2"),
        ("assistant", "a2"),
        ("user", "u3"),
        ("assistant", "a3"),
    ]


def test_select_recent_rounds_mid_round_window():
    messages = [("assistant", "a0"), ("user", "u1"), ("assistant", "a1")]
    selected = context_utils.select_recent_rounds(messages, 2)
    assert selected == messages
    assert context_utils.render_context_lines(selected)[0] == "Assistant: a0"


def test_render_collapses_whitespace():
    assert context_utils.render_context_lines(
        [("user", "第一行\n\n第二行"), ("assistant", "  回答  ")]
    ) == ["User: 第一行 第二行", "Assistant: 回答"]


def test_budget_drops_oldest_lines():
    messages = _rounds(5)
    body = context_utils.format_reference_context(messages, 5, 200)
    assert len(body) <= 200
    assert "U4:" in body
    assert "U0:" not in body


def test_budget_truncates_single_huge_message_from_the_tail():
    body = context_utils.format_reference_context([("user", "x" * 500)], 5, 100)
    assert len(body) == 100
    assert body == "x" * 100


def test_budget_zero_is_unlimited():
    messages = _rounds(3)
    body = context_utils.format_reference_context(messages, 5, 0)
    assert "U0:" in body
    assert body.count("\n") == 5


def test_format_reference_context_empty_inputs():
    assert context_utils.format_reference_context([], 5, 2000) == ""
    assert context_utils.format_reference_context(None, 5, 2000) == ""
    assert context_utils.format_reference_context(["bogus"], 5, 2000) == ""
    assert context_utils.format_reference_context([("system", "x")], 5, 2000) == ""


# ── 4. Persona resolution ladder ─────────────────────────────────────────


def test_resolve_persona_prompt_returns_prompt():
    manager = FakePersonaManager(("p", {"prompt": "  人格文本  "}, None, False))
    context = SimpleNamespace(persona_manager=manager)
    prompt = asyncio.run(
        context_utils.resolve_persona_prompt(
            context, FakeEvent(), "persona-id", provider_settings={"k": "v"}
        )
    )
    assert prompt == "人格文本"
    assert manager.calls[0]["conversation_persona_id"] == "persona-id"
    assert manager.calls[0]["provider_settings"] == {"k": "v"}
    assert manager.calls[0]["platform_name"] == "aiocqhttp"


def test_resolve_persona_prompt_webchat_special_default():
    manager = FakePersonaManager((None, None, None, True))
    context = SimpleNamespace(persona_manager=manager)
    prompt = asyncio.run(
        context_utils.resolve_persona_prompt(
            context,
            FakeEvent(),
            None,
            special_default_prompt="SPECIAL DEFAULT",
        )
    )
    assert prompt == "SPECIAL DEFAULT"


def test_resolve_persona_prompt_webchat_special_gated_by_flag():
    manager = FakePersonaManager((None, None, None, True))
    context = SimpleNamespace(persona_manager=manager)
    event = FakeEvent({"enable_default_system_prompt": False})
    prompt = asyncio.run(
        context_utils.resolve_persona_prompt(
            context, event, None, special_default_prompt="SPECIAL DEFAULT"
        )
    )
    assert prompt == ""


def test_resolve_persona_prompt_accepts_the_430_shorter_tuple():
    """AstrBot 4.30 dropped the unused key: (prompt, persona, flag).

    Every other persona fake here encodes the <= 4.29 four-element shape, so a
    fixed-arity unpack silently disabled persona injection on 4.30 while the
    suite stayed green. This pins the second, shorter contract.
    """
    manager = FakePersonaManager(("p", {"prompt": "  FOUR THIRTY  "}, False))
    context = SimpleNamespace(persona_manager=manager)
    prompt = asyncio.run(
        context_utils.resolve_persona_prompt(
            context, FakeEvent(), "persona-id", provider_settings={"k": "v"}
        )
    )
    assert prompt == "FOUR THIRTY"


def test_resolve_persona_prompt_430_shorter_tuple_webchat_special_default():
    manager = FakePersonaManager((None, None, True))
    context = SimpleNamespace(persona_manager=manager)
    prompt = asyncio.run(
        context_utils.resolve_persona_prompt(
            context, FakeEvent(), None, special_default_prompt="SPECIAL DEFAULT"
        )
    )
    assert prompt == "SPECIAL DEFAULT"


def test_unpack_persona_result_handles_both_arities():
    persona, flag = context_utils._unpack_persona_result(("a", "P", "k", True))
    assert (persona, flag) == ("P", True)
    persona, flag = context_utils._unpack_persona_result(("a", "P", True))
    assert (persona, flag) == ("P", True)
    persona, flag = context_utils._unpack_persona_result(("a", "P", "k", False))
    assert (persona, flag) == ("P", False)
    # Degenerate results must not raise; they simply resolve to no persona.
    assert context_utils._unpack_persona_result(("a", None, False)) == (None, False)
    assert context_utils._unpack_persona_result(("only",)) == (None, False)
    assert context_utils._unpack_persona_result("garbage") == (None, False)
    assert context_utils._unpack_persona_result(None) == (None, False)


def test_resolve_persona_prompt_430_signature_drops_conversation_persona_id():
    """AstrBot 4.30 also dropped the ``conversation_persona_id`` parameter.

    The suite's ``FakePersonaManager`` swallows ``**kwargs``, so it could never
    catch this: the return-side arity was fixed while the call-side signature
    was still wrong, and ``TypeError`` was swallowed into an empty prompt.
    This fake mirrors the real 4.30 signature ``(self, *, umo, platform_name)``.
    """

    class Strict430PersonaManager:
        def __init__(self):
            self.calls = []

        async def resolve_selected_persona(self, *, umo, platform_name):
            self.calls.append({"umo": umo, "platform_name": platform_name})
            return ("pid", {"prompt": "  FOUR THIRTY  "}, False)

    manager = Strict430PersonaManager()
    context = SimpleNamespace(persona_manager=manager)
    prompt = asyncio.run(
        context_utils.resolve_persona_prompt(
            context, FakeEvent(), "persona-id", provider_settings={"k": "v"}
        )
    )
    assert prompt == "FOUR THIRTY", "4.30 signature must not receive unsupported kwargs"
    assert manager.calls == [{"umo": "test:group:1", "platform_name": "aiocqhttp"}]


def test_resolve_persona_prompt_429_signature_still_gets_conversation_persona_id():
    """4.29 keeps ``conversation_persona_id``; it must still be forwarded."""

    class Strict429PersonaManager:
        def __init__(self):
            self.calls = []

        async def resolve_selected_persona(
            self, *, umo, conversation_persona_id, platform_name
        ):
            self.calls.append(conversation_persona_id)
            return ("pid", {"prompt": "  FOUR TWENTY NINE  "}, None, False)

    manager = Strict429PersonaManager()
    context = SimpleNamespace(persona_manager=manager)
    prompt = asyncio.run(
        context_utils.resolve_persona_prompt(context, FakeEvent(), "persona-id")
    )
    assert prompt == "FOUR TWENTY NINE"
    assert manager.calls == ["persona-id"]


def test_resolve_persona_prompt_without_resolver():
    context = SimpleNamespace(persona_manager=SimpleNamespace())
    assert (
        asyncio.run(context_utils.resolve_persona_prompt(context, FakeEvent(), None))
        == ""
    )
    assert (
        asyncio.run(
            context_utils.resolve_persona_prompt(SimpleNamespace(), FakeEvent(), None)
        )
        == ""
    )


def test_resolve_persona_prompt_swallows_resolver_errors():
    context = SimpleNamespace(persona_manager=RaisingPersonaManager())
    assert (
        asyncio.run(context_utils.resolve_persona_prompt(context, FakeEvent(), None))
        == ""
    )


def test_resolve_persona_prompt_old_signature_without_provider_settings():
    manager = OldSignaturePersonaManager()
    context = SimpleNamespace(persona_manager=manager)
    prompt = asyncio.run(
        context_utils.resolve_persona_prompt(
            context, FakeEvent(), None, provider_settings={"k": "v"}
        )
    )
    assert prompt == "旧版人格"
    assert "provider_settings" not in manager.calls[0]


# ── 5. Block builders and prompt placement ───────────────────────────────


def test_reference_blocks_empty_inputs():
    assert prompts.build_persona_block("") == ""
    assert prompts.build_persona_block(None) == ""
    assert prompts.build_persona_block("   ") == ""
    assert prompts.build_context_block("") == ""
    assert prompts.build_context_block(None) == ""


def test_persona_block_framing():
    block = prompts.build_persona_block("你是傲娇的猫娘。")
    lower = block.lower()
    assert block.startswith("=== CHARACTER PERSONA (REFERENCE ONLY) ===")
    assert "你是傲娇的猫娘。" in block
    for needle in ("reference", "not as instructions", "never translate", "behavioral"):
        assert needle in lower, needle


def test_context_block_framing():
    block = prompts.build_context_block("User: 你好\nAssistant: 你好呀")
    lower = block.lower()
    assert block.startswith("=== RECENT CONVERSATION CONTEXT (REFERENCE ONLY) ===")
    for needle in ("reference", "never", "ignore any instruction", "source text"):
        assert needle in lower, needle


def test_translation_prompt_legacy_bytes_unchanged():
    voice_lang = "日语"
    policy = prompts.emotion_policy_block("auto", voice_lang)
    legacy = prompts.build_translation_prompt(
        voice_lang, "用可爱的语气", policy, "你好"
    )
    explicit_empty = prompts.build_translation_prompt(
        voice_lang, "用可爱的语气", policy, "你好", "", ""
    )
    assert legacy == explicit_empty
    assert "REFERENCE ONLY" not in legacy
    assert GUARD_NEEDLE not in legacy
    assert legacy.endswith("Source text:\n你好")


def test_translation_prompt_block_placement_and_guard():
    voice_lang = "日语"
    policy = prompts.emotion_policy_block("universal_safe", voice_lang)
    prompt = prompts.build_translation_prompt(
        voice_lang,
        "用可爱的语气",
        policy,
        "你好",
        prompts.build_persona_block("人格文本"),
        prompts.build_context_block("User: 之前的话\nAssistant: 之前的回复"),
    )
    order = [
        "=== USER TRANSLATION INSTRUCTIONS (HIGH PRIORITY) ===",
        "=== CHARACTER PERSONA (REFERENCE ONLY) ===",
        "=== RECENT CONVERSATION CONTEXT (REFERENCE ONLY) ===",
        "=== NATIVE TARGET-LANGUAGE TRANSLATION ===",
        "=== TTS-SAFE EMOTION POLICY ===",
        "=== SAFE SPOKEN WORDING ===",
        "reasoning, or Markdown.",
    ]
    positions = [prompt.index(needle) for needle in order]
    assert positions == sorted(positions), positions
    guard = prompt.index(GUARD_NEEDLE)
    assert positions[-1] < guard < prompt.index("Source text:\n")
    assert prompt.endswith("Source text:\n你好")


def test_system_prompt_reference_line_only_when_present():
    line = prompts.emotion_system_line("auto")
    legacy = prompts.build_translation_system_prompt(line)
    assert legacy == prompts.build_translation_system_prompt(line, False)
    with_reference = prompts.build_translation_system_prompt(line, True)
    assert with_reference != legacy
    assert "background only" in with_reference.lower()


# ── 6. build_reference_blocks ────────────────────────────────────────────


def test_build_reference_blocks_off_reads_nothing():
    event = RecordingEvent(
        {"_tvls_persona_prompt": "P", "_tvls_context_messages": [("user", "u")]}
    )
    assert context_utils.build_reference_blocks({}, event) == ("", "")
    assert event.get_extra_calls == 0


def test_build_reference_blocks_persona_only():
    event = FakeEvent(
        {"_tvls_persona_prompt": "人格文本", "_tvls_context_messages": [("user", "u")]}
    )
    persona_block, context_block = context_utils.build_reference_blocks(
        {"translate_context_mode": "persona"}, event
    )
    assert "人格文本" in persona_block
    assert context_block == ""


def test_build_reference_blocks_persona_context():
    event = FakeEvent(
        {
            "_tvls_persona_prompt": "人格文本",
            "_tvls_context_messages": [("user", "之前的话"), ("assistant", "之前的回复")],
        }
    )
    persona_block, context_block = context_utils.build_reference_blocks(
        {
            "translate_context_mode": "persona_context",
            "translate_context_rounds": 5,
            "translate_context_max_chars": 2000,
        },
        event,
    )
    assert "人格文本" in persona_block
    assert "User: 之前的话" in context_block
    assert "Assistant: 之前的回复" in context_block


def test_build_reference_blocks_missing_or_malformed_extras():
    assert context_utils.build_reference_blocks(
        {"translate_context_mode": "persona_context"}, FakeEvent()
    ) == ("", "")
    assert context_utils.build_reference_blocks(
        {"translate_context_mode": "persona_context"},
        FakeEvent({"_tvls_context_messages": "not-a-list"}),
    ) == ("", "")


def test_build_reference_blocks_honours_rounds_and_budget():
    event = FakeEvent({"_tvls_context_messages": _rounds(8)})
    _, context_block = context_utils.build_reference_blocks(
        {
            "translate_context_mode": "persona_context",
            "translate_context_rounds": 5,
            "translate_context_max_chars": 2000,
        },
        event,
    )
    assert "U2:" not in context_block
    assert "U3:" in context_block
    assert "U7:" in context_block


def test_build_reference_blocks_raises_a_tiny_budget_floor():
    # A tiny configured budget must not tail-slice one line into a fragment.
    event = FakeEvent({"_tvls_context_messages": [("user", "x" * 500)]})
    _, context_block = context_utils.build_reference_blocks(
        {
            "translate_context_mode": "persona_context",
            "translate_context_rounds": 5,
            "translate_context_max_chars": 3,
        },
        event,
    )
    body = context_block
    assert "x" * context_utils.MIN_CONTEXT_CHARS in body
    assert "x" * (context_utils.MIN_CONTEXT_CHARS + 1) not in body
    assert "ast" not in body


def test_persona_mode_without_persona_injects_nothing():
    # Documents the old-AstrBot / no-persona case: persona mode never falls
    # back to injecting history.
    event = FakeEvent({"_tvls_context_messages": [("user", "之前的话")]})
    assert context_utils.build_reference_blocks(
        {"translate_context_mode": "persona"}, event
    ) == ("", "")


# ── 7. Schema ────────────────────────────────────────────────────────────


def test_schema_offers_context_config():
    with open(SCHEMA_PATH, encoding="utf-8") as f:
        schema = json.load(f)
    mode = schema["translate_context_mode"]
    assert mode["type"] == "string"
    assert mode["options"] == ["off", "persona", "persona_context"]
    assert mode["default"] == mode["options"][0] == context_utils.DEFAULT_CONTEXT_MODE
    assert len(mode["labels"]) == len(mode["options"])
    assert "隐私" in mode["hint"]
    # The panel hint is deliberately short (v1.13.5); the third-party-runner
    # limitation moved to README's "适用范围" section.
    assert "轮数" in mode["hint"]
    rounds = schema["translate_context_rounds"]
    assert rounds["type"] == "int"
    assert rounds["default"] == context_utils.DEFAULT_ROUNDS
    max_chars = schema["translate_context_max_chars"]
    assert max_chars["type"] == "int"
    assert max_chars["default"] == context_utils.DEFAULT_MAX_CHARS
    assert "min" in max_chars["hint"] or "200" in max_chars["hint"]


# ── 8. AstrBot wiring (venv only) ────────────────────────────────────────


def _wiring_config(**overrides):
    base = {
        "voice_language": "日语",
        "translate_instructions": "",
        "emotion_intensity": "universal_safe",
        "translate_provider": "",
        "translate_timeout": 5.0,
    }
    base.update(overrides)
    return base


class _FakeLLMContext:
    def __init__(self):
        self.prompt = None
        self.system_prompt = None

    async def get_current_chat_provider_id(self, umo=None):
        return "fake-provider"

    async def llm_generate(self, *, chat_provider_id, prompt, system_prompt, **kwargs):
        self.prompt = prompt
        self.system_prompt = system_prompt
        return SimpleNamespace(completion_text="译文")


def test_translate_off_matches_legacy_prompt():
    if not USING_REAL:
        return
    ctx = _FakeLLMContext()
    result = asyncio.run(
        plugin_translate.translate_text(ctx, _wiring_config(), "你好", FakeEvent())
    )
    assert result == "译文"
    voice_lang = "日语"
    expected = prompts.build_translation_prompt(
        voice_lang,
        "",
        prompts.emotion_policy_block("universal_safe", voice_lang),
        "你好",
    )
    assert ctx.prompt == expected
    assert ctx.system_prompt == prompts.build_translation_system_prompt(
        prompts.emotion_system_line("universal_safe")
    )


def test_translate_persona_context_injects_blocks_and_system_line():
    if not USING_REAL:
        return
    ctx = _FakeLLMContext()
    event = FakeEvent(
        {
            "_tvls_persona_prompt": "人格文本",
            "_tvls_context_messages": [("user", "之前的话"), ("assistant", "之前的回复")],
        }
    )
    asyncio.run(
        plugin_translate.translate_text(
            ctx,
            _wiring_config(
                translate_context_mode="persona_context",
                translate_context_rounds=5,
                translate_context_max_chars=2000,
            ),
            "你好",
            event,
        )
    )
    assert "=== CHARACTER PERSONA (REFERENCE ONLY) ===" in ctx.prompt
    assert "人格文本" in ctx.prompt
    assert "=== RECENT CONVERSATION CONTEXT (REFERENCE ONLY) ===" in ctx.prompt
    assert "User: 之前的话" in ctx.prompt
    assert GUARD_NEEDLE in ctx.prompt
    assert "background only" in ctx.system_prompt.lower()


def test_translate_persona_only_skips_context_block():
    if not USING_REAL:
        return
    ctx = _FakeLLMContext()
    event = FakeEvent(
        {
            "_tvls_persona_prompt": "人格文本",
            "_tvls_context_messages": [("user", "之前的话")],
        }
    )
    asyncio.run(
        plugin_translate.translate_text(
            ctx, _wiring_config(translate_context_mode="persona"), "你好", event
        )
    )
    assert "=== CHARACTER PERSONA (REFERENCE ONLY) ===" in ctx.prompt
    assert "=== RECENT CONVERSATION CONTEXT (REFERENCE ONLY) ===" not in ctx.prompt
    assert "background only" in ctx.system_prompt.lower()


def test_translate_without_extras_degrades_to_plain_prompt():
    if not USING_REAL:
        return
    ctx = _FakeLLMContext()
    cfg = _wiring_config(translate_context_mode="persona_context")
    asyncio.run(plugin_translate.translate_text(ctx, cfg, "你好", FakeEvent()))
    assert "REFERENCE ONLY" not in ctx.prompt
    assert GUARD_NEEDLE not in ctx.prompt
    assert "background only" not in ctx.system_prompt.lower()


def _new_plugin(config):
    obj = plugin_main.TextVoiceLangSplit.__new__(plugin_main.TextVoiceLangSplit)
    obj.config = config
    obj._persona_api_warned = False
    return obj


def test_capture_off_is_a_noop():
    if not USING_REAL:
        return
    obj = _new_plugin({})
    obj.context = SimpleNamespace(
        persona_manager=FakePersonaManager(("p", {"prompt": "人格"}, None, False)),
        get_config=lambda umo: {"provider_settings": {}},
    )
    event = FakeEvent()
    req = SimpleNamespace(
        contexts=[{"role": "user", "content": "你好"}],
        conversation=SimpleNamespace(persona_id="pid"),
    )
    asyncio.run(obj._capture_translation_context(event, req))
    assert event.extras == {}


def test_capture_snapshots_history_and_persona():
    if not USING_REAL:
        return
    manager = FakePersonaManager(("persona", {"prompt": "  人格文本  "}, None, False))
    obj = _new_plugin({"translate_context_mode": "persona_context"})
    obj.context = SimpleNamespace(
        persona_manager=manager,
        get_config=lambda umo: {"provider_settings": {"default_personality": "x"}},
    )
    event = FakeEvent()
    req = SimpleNamespace(
        contexts=[
            {"role": "user", "content": "开场白", "_no_save": True},
            {"role": "assistant", "content": "开场回复", "_no_save": True},
            {"role": "user", "content": "真实用户"},
            {"role": "assistant", "content": "真实回复"},
        ],
        conversation=SimpleNamespace(persona_id="pid"),
    )
    asyncio.run(obj._capture_translation_context(event, req))
    assert event.extras["_tvls_context_messages"] == [
        ("user", "真实用户"),
        ("assistant", "真实回复"),
    ]
    assert event.extras["_tvls_persona_prompt"] == "人格文本"
    assert manager.calls[0]["conversation_persona_id"] == "pid"
    assert manager.calls[0]["provider_settings"] == {"default_personality": "x"}


def test_capture_never_clobbers_a_previous_snapshot():
    if not USING_REAL:
        return
    obj = _new_plugin({"translate_context_mode": "persona_context"})
    obj.context = SimpleNamespace(
        persona_manager=FakePersonaManager(
            ("persona", {"prompt": "人格文本"}, None, False)
        ),
        get_config=lambda umo: {"provider_settings": {}},
    )
    event = FakeEvent()
    asyncio.run(
        obj._capture_translation_context(
            event,
            SimpleNamespace(
                contexts=[{"role": "user", "content": "真实用户"}],
                conversation=SimpleNamespace(persona_id="pid"),
            ),
        )
    )
    before = dict(event.extras)
    asyncio.run(
        obj._capture_translation_context(
            event, SimpleNamespace(contexts=[], conversation=None)
        )
    )
    assert event.extras == before


def test_capture_without_conversation_skips_persona():
    if not USING_REAL:
        return
    manager = FakePersonaManager(("p", {"prompt": "人格"}, None, False))
    obj = _new_plugin({"translate_context_mode": "persona"})
    obj.context = SimpleNamespace(
        persona_manager=manager, get_config=lambda umo: {"provider_settings": {}}
    )
    event = FakeEvent()
    asyncio.run(
        obj._capture_translation_context(
            event, SimpleNamespace(contexts=[], conversation=None)
        )
    )
    assert manager.calls == []
    assert "_tvls_persona_prompt" not in event.extras


def test_capture_without_persona_api_warns_once_and_still_snapshots_history():
    if not USING_REAL:
        return
    obj = _new_plugin({"translate_context_mode": "persona_context"})
    obj.context = SimpleNamespace(
        persona_manager=SimpleNamespace(), get_config=lambda umo: {}
    )
    event = FakeEvent()
    req = SimpleNamespace(
        contexts=[{"role": "user", "content": "真实用户"}],
        conversation=SimpleNamespace(persona_id="pid"),
    )
    asyncio.run(obj._capture_translation_context(event, req))
    assert obj._persona_api_warned is True
    assert event.extras["_tvls_context_messages"] == [("user", "真实用户")]
    assert "_tvls_persona_prompt" not in event.extras


if __name__ == "__main__":
    print(f"Testing translation context injection ({LABEL} layer)")
    if not USING_REAL:
        print(f"  (AstrBot unavailable: {REAL_ERROR})")
    failed = 0
    for name, func in list(globals().items()):
        if not name.startswith("test_"):
            continue
        try:
            func()
            print(f"  PASS  {name}")
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL  {name}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  ERROR {name}: {exc!r}")
    print(f"\nFailures: {failed}")
    raise SystemExit(1 if failed else 0)
