"""Phase 1 parity tests: new split modules vs the pre-split v1.8.0 main.py.

REAL layer only (requires AstrBot venv + git tag v1.8.0): loads the v1.8.0
main.py source from git and compares byte-for-byte against the new
prompts.py / text_utils.py / translate.py modules. This is the acceptance
evidence for the "zero behavior change" split.

Run: & "D:\\AstrBotLauncher-0.1.5.5\\AstrBot\\venv\\Scripts\\python.exe" tests\\test_split_parity.py
"""

import asyncio
import importlib.util
import re
import subprocess
import sys

PLUGIN_DIR = (
    r"D:\AstrBotLauncher-0.1.5.5\AstrBot\data\plugins\astrbot_plugin_text_voice_lang_split"
)
REF_FILE = PLUGIN_DIR + r"\tests\_ref_main_v180.py"
PARITY_TEXT = "PARITY_RESULT"
PARITY_TOKEN = "__parity_captured__"

# `antml:parameter` guards the v1.8.0 snapshot's bare import of a module that
# AstrBot 4.30 deleted. The replacement keeps the name bound so every call site
# in the snapshot still resolves, and mirrors the live plugin's degradation.
_GUARDED_SESSION_SERVICE_IMPORT_PATTERN = re.compile(
    r"^from astrbot\.core\.star\.session_llm_manager import SessionServiceManager$",
    re.MULTILINE,
)
_GUARDED_SESSION_SERVICE_IMPORT = (
    "try:\n"
    "    from astrbot.core.star.session_llm_manager import SessionServiceManager\n"
    "except ImportError:  # AstrBot >= 4.30 removed the module\n"
    "    SessionServiceManager = None"
)

sys.path.insert(0, r"D:\AstrBotLauncher-0.1.5.5\AstrBot")
sys.path.insert(0, r"D:\AstrBotLauncher-0.1.5.5\AstrBot\data\plugins")


def _load_old_main():
    src = subprocess.run(
        ["git", "show", "v1.8.0:main.py"],
        cwd=PLUGIN_DIR,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    # The v1.8.0 snapshot is executed on the *current* AstrBot. 4.30 removed
    # `astrbot.core.star.session_llm_manager`, so the snapshot's bare import
    # raises ModuleNotFoundError and the whole parity gate cannot even load.
    # Degrade it the exact way the live plugin does: the module is only used to
    # gate TTS per session, which the split logic under test never exercises.
    src = _GUARDED_SESSION_SERVICE_IMPORT_PATTERN.sub(
        _GUARDED_SESSION_SERVICE_IMPORT,
        src,
    )
    with open(REF_FILE, "w", encoding="utf-8", newline="\n") as f:
        f.write(src)
    spec = importlib.util.spec_from_file_location(
        "astrbot_plugin_text_voice_lang_split._ref_main_v180", REF_FILE
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


OLD = _load_old_main()

from astrbot_plugin_text_voice_lang_split import prompts, text_utils  # noqa: E402

OldCls = OLD.TextVoiceLangSplit

# ── Fakes to capture the old inline translation prompt ────────────────────


class _FakeResp:
    def __init__(self, text):
        self.completion_text = text


class _FakeCtx:
    def __init__(self):
        self.captured = {}

    async def get_current_chat_provider_id(self, umo=None):
        return "parity_provider"

    async def llm_generate(self, *, chat_provider_id, prompt, system_prompt, **kw):
        self.captured[PARITY_TOKEN] = prompt
        self.captured["system_prompt"] = system_prompt
        return _FakeResp(PARITY_TEXT)


class _FakeEvent:
    def get_extra(self, key, default=None):
        return default

    @property
    def unified_msg_origin(self):
        return "parity:group:session"


def _old_translate_capture(config, text):
    ctx = _FakeCtx()
    ev = _FakeEvent()
    obj = OldCls.__new__(OldCls)
    obj.config = config
    obj.context = ctx
    result = asyncio.run(obj._translate_text(text, ev))
    assert result == PARITY_TEXT, f"capture failed: {result!r}"
    return ctx.captured[PARITY_TOKEN], ctx.captured["system_prompt"]


def _new_prompt_pair(config, text):
    voice_lang = config.get("voice_language", "Japanese")
    instructions = config.get("translate_instructions", "").strip()
    mode = config.get("emotion_intensity", "auto")
    policy = prompts.emotion_policy_block(mode, voice_lang)
    sys_line = prompts.emotion_system_line(mode)
    return (
        prompts.build_translation_prompt(voice_lang, instructions, policy, text),
        prompts.build_translation_system_prompt(sys_line),
    )


# ── Test batteries ────────────────────────────────────────────────────────

# v1.11.0 changed the fallback target for unknown/empty values and added two
# modes, so byte-parity is only meaningful for explicit legacy mode names.
# (The fallback change itself is covered by test_translation_prompt.py.)
LEGACY_MODES = ["auto", "  AUTO  ", "expressive", "restrained"]
LANGS = ["Japanese", "日本語", "英语", "English"]
STRIP_CASES = [
    "",
    "plain text",
    "<think>reasoning</think> response final answer",
    "<think>a</think><think>b</think> response out",
    "no think here response",
    "think<think>x</think>tail",
    "</think>orphan",
    "hello\n\n\n\nworld",
    "  spaced  ",
    "some response with <think>hidden</think> text",
    "<think>deepseek thinking</think>\nresponse\nHello there",
    "普通中文文本",
]
FILTER_CASES = [
    "",
    "plain text",
    "```python\ncode block\n``` after",
    "inline `code` here",
    "[link text](https://example.com) after",
    "check https://example.com/a?b=1&c=2 path",
    "中文 https://example.com/中文路径 more 中文",
    "**bold** and *italic* and ~strike~",
    "mixed https://a.b/c (para) `x` [t](u)",
]
FILTER_PATTERNS = [
    [],
    ["\\[.*?\\]"],
    ["呜+", "~+"],
]
PROMPT_CONFIGS = [
    {"voice_language": "Japanese", "translate_instructions": "", "emotion_intensity": "auto"},
    {"voice_language": "日本語", "translate_instructions": "用温柔的语气", "emotion_intensity": "expressive"},
    {"voice_language": "English", "translate_instructions": "Keep honorifics.", "emotion_intensity": "restrained"},
    # v1.11.0 note: an unknown value no longer resolves to "auto", so the
    # byte-parity battery uses an explicit legacy mode here. The fallback
    # change itself is covered by test_translation_prompt.py.
    {"voice_language": "英语", "translate_instructions": "  ", "emotion_intensity": "auto"},
    {"voice_language": "Korean", "translate_instructions": "Translate songs lyrically.", "emotion_intensity": "auto"},
]
PROMPT_TEXTS = [
    "Hello, how are you today?",
    "The meeting is at 3pm. Please be on time.",
    "我好累，今天就到这吧。",
]


def test_emotion_policy_constants_byte_identical():
    """The three legacy policy texts and their system lines must not drift."""
    for name in (
        "_EMOTION_POLICY_RESTRAINED",
        "_EMOTION_POLICY_AUTO",
        "_EMOTION_POLICY_EXPRESSIVE",
    ):
        old = getattr(OLD, name)
        new = getattr(prompts, name)
        assert old == new, (
            f"{name} drifted:\n--- old ({len(old)} chars) ---\n{old}\n"
            f"--- new ({len(new)} chars) ---\n{new}"
        )
    old_lines = getattr(OLD, "_EMOTION_SYSTEM_LINES")
    new_lines = getattr(prompts, "_EMOTION_SYSTEM_LINES")
    for key, value in old_lines.items():
        assert new_lines.get(key) == value, f"_EMOTION_SYSTEM_LINES[{key!r}] drifted"


def test_new_models_are_purely_additive():
    """v1.11.0 adds modes; it must not rewrite any v1.8.0 mode entry."""
    old_lines = getattr(OLD, "_EMOTION_SYSTEM_LINES")
    new_lines = getattr(prompts, "_EMOTION_SYSTEM_LINES")
    added = set(new_lines) - set(old_lines)
    assert added == {"universal_safe", "drama3"}, (
        f"unexpected mode keys added or removed: {sorted(added)}"
    )
    for name in ("_EMOTION_POLICY_UNIVERSAL_SAFE", "_EMOTION_POLICY_DRAMA3"):
        assert isinstance(getattr(prompts, name), str), f"{name} must exist"


def test_legacy_mode_parity():
    """Legacy modes (and unknown values, which now fall back to the new
    default) are compared separately from the new modes."""
    for mode in LEGACY_MODES:
        for lang in LANGS:
            old = OldCls._emotion_policy_block(mode, lang)
            new = prompts.emotion_policy_block(mode, lang)
            assert old == new, f"block differs for mode={mode!r} lang={lang!r}"


def test_strip_thinking_parity():
    for case in STRIP_CASES:
        old = OldCls._strip_thinking(case)
        new = text_utils.strip_thinking(case)
        assert old == new, f"strip_thinking differs for {case!r}: {old!r} vs {new!r}"


def test_filter_parity():
    for patterns in FILTER_PATTERNS:
        old_obj = OldCls.__new__(OldCls)
        old_obj.config = {"remove_patterns": patterns}
        old_obj._compile_filter_patterns()
        for case in FILTER_CASES:
            old = old_obj._filter_text_for_tts(case)
            new = text_utils.filter_text_for_tts(case, text_utils.compile_filter_patterns(patterns))
            assert old == new, (
                f"filter differs for {case!r} patterns={patterns!r}: {old!r} vs {new!r}"
            )


def test_compile_filter_patterns_parity():
    old_obj = OldCls.__new__(OldCls)
    old_obj.config = {"remove_patterns": ["(invalid"]}
    old_obj._compile_filter_patterns()
    old = old_obj._filter_patterns
    new = text_utils.compile_filter_patterns(["(invalid"])
    assert len(old) == len(new) == 0, "invalid regex must be skipped, not raised"


def test_translation_prompt_parity():
    for config in PROMPT_CONFIGS:
        for text in PROMPT_TEXTS:
            old_prompt, old_sys = _old_translate_capture(config, text)
            new_prompt, new_sys = _new_prompt_pair(config, text)
            assert old_prompt == new_prompt, (
                f"prompt differs for config={config!r} text={text!r}:\n"
                f"--- old ({len(old_prompt)} chars) ---\n{old_prompt}\n"
                f"--- new ({len(new_prompt)} chars) ---\n{new_prompt}"
            )
            assert old_sys == new_sys, (
                f"system prompt differs for config={config!r} text={text!r}:\n"
                f"--- old ({len(old_sys)} chars) ---\n{old_sys}\n"
                f"--- new ({len(new_sys)} chars) ---\n{new_sys}"
            )


if __name__ == "__main__":
    print("Testing v1.8.0 <-> split-module parity (REAL layer)")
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
    print(f"\nParity failures: {failed}")
    raise SystemExit(1 if failed else 0)
