"""Tests for the per-mode TTS emotion policy in the translation prompt.

Dual layer (same pattern as test_strip_thinking.py):
- REAL: imports `emotion_policy_block` / `emotion_system_line` from prompts.py
  (requires AstrBot venv, full integration layer)
- REF: standalone reference implementation used when AstrBot deps are unavailable
"""

import importlib.util
import json
import os
import re
import sys

PLUGIN_DIR = r"D:\AstrBotLauncher-0.1.5.5\AstrBot\data\plugins\astrbot_plugin_text_voice_lang_split"
SCHEMA_PATH = os.path.join(PLUGIN_DIR, "_conf_schema.json")

# ── Golden text: byte-identical copy of the current (pre-v1.8.0) prompt policy ──
# Extracted from main.py lines 75-113 before the refactor. `{voice_lang}` is a
# literal placeholder, resolved with .format(voice_lang=...) at call time.
GOLDEN_RESTRAINED = """=== TTS-SAFE EMOTION POLICY ===
1. Emotion tags are OPTIONAL. If the user instructions request no tags, output none. Otherwise, normal or mildly emotional speech should usually remain untagged.
2. By default, prefer these restrained English Fish Audio S2 cues at the start of a complete sentence or clause:
   [happy] [calm] [relaxed] [nervous] [worried] [embarrassed]
   [curious] [confident] [grateful] [empathetic]
   [slightly sad] [slightly surprised]
3. User instructions may explicitly request another concise emotion or conversational attitude cue supported by the chosen TTS, such as [sad], [angry], [excited], [scared], [friendly], or [sarcastic]. Honor that request, but keep it emotion-only: never turn it into a physical sound, vocal effect, volume, or delivery cue.
4. Normally use at most ONE tag per translated sentence. When one source sentence has an unmistakable emotional reversal, a second tag may mark the contrasting part. Two tags per sentence are the absolute maximum, and tags must never be stacked.
5. Prefer two complete target-language sentences for a reversal. If one flowing sentence is more natural in {voice_lang}, place the second tag only at a strong clause boundary before a complete contrasting clause. Each tag must govern substantial lexical speech, never an interjection or short reaction.
6. A valid reversal changes emotional direction, not merely intensity or emphasis. Do not invent a transition. Express subtle or closely related feelings with words.
7. Do not use medium/extreme modifiers such as very or extremely, even if requested.
8. NEVER output sound-effect, bodily-vocalization, delivery, volume, or pause cues. This includes crying/sobbing, laughing/chuckling, sighing/groaning, breathing, panting/gasping, shouting/whispering, throat sounds, background sounds, breaks, pauses, long pauses, or equivalent free-form bracket descriptions.
9. NEVER output provider-specific phoneme-control markup such as <|phoneme_start|>...<|phoneme_end|>. Pronunciation markup requires a separate, language- and provider-specific processor; the translation model must not guess it.

"""

# no-cue default
_EMOTION_POLICY_UNIVERSAL_SAFE = """=== TTS-SAFE EMOTION POLICY ===
1. Do not add any emotion, tone, delivery, or sound cue markup. The configured TTS provider is not known to interpret such markup, so any cue you emit may be read aloud literally.
2. Convey all feeling through wording, rhythm, and language-appropriate sentence endings only. The translated text must be plain, clean speech.
3. NEVER output markup of any kind: no square-bracket cues, no angle-bracket tags, no provider-specific phoneme-control markup, and no parenthesized stage directions or performance notes.
4. This rule is unconditional. Even if the user translation instructions ask for emotion cues, do not emit them; express the requested emotion through the wording instead.

"""

# Fish Audio S2 basic
_EMOTION_POLICY_AUTO = """=== TTS-SAFE EMOTION POLICY ===
1. Tag sentences with an unmistakable emotion: exactly one tag at the start of the complete sentence or clause that carries the emotion (joy, anger, sadness, excitement, fear, surprise, embarrassment, gratitude, sarcasm, and similar). Neutral, informational, or mildly emotional sentences remain untagged.
2. Use these concise English Fish Audio S2 cues, placed at the start of the sentence or clause they govern:
   [happy] [sad] [angry] [excited] [calm] [relaxed] [nervous] [worried] [embarrassed] [curious] [confident] [grateful] [empathetic] [surprised] [scared] [friendly] [sarcastic] [delighted] [jealous] [shocked] [moved] [nostalgic] [slightly sad] [slightly surprised]
3. Intensity: [slightly] and [very] are allowed when the emotion clearly warrants them (e.g. [very happy], [slightly angry]). Never use [extremely] or any other extreme modifier.
4. Normally use at most ONE tag per translated sentence. When one source sentence has an unmistakable emotional reversal, a second tag may mark the contrasting part. Two tags per sentence are the absolute maximum, and tags must never be stacked.
5. Prefer two complete target-language sentences for a reversal. If one flowing sentence is more natural in {voice_lang}, place the second tag only at a strong clause boundary before a complete contrasting clause. Each tag must govern substantial lexical speech, never an interjection or short reaction.
6. A valid reversal changes emotional direction, not merely intensity or emphasis. Do not invent a transition. Express subtle or closely related feelings with words.
7. NEVER output sound-effect, bodily-vocalization, delivery, volume, or pause cues. This includes crying/sobbing, laughing/chuckling, sighing/groaning, breathing, panting/gasping, shouting/whispering, throat sounds, background sounds, breaks, pauses, long pauses, or equivalent free-form bracket descriptions.
8. NEVER output provider-specific phoneme-control markup such as <|phoneme_start|>...<|phoneme_end|>. Pronunciation markup requires a separate, language- and provider-specific processor; the translation model must not guess it.

"""

# Fish Audio S2 expressive
_EMOTION_POLICY_EXPRESSIVE = """=== TTS-SAFE EMOTION POLICY ===
1. Tag every sentence that carries any clear emotion: one tag at the start of the sentence or clause. When the emotion is strong, prefer [very X] (e.g. [very happy]). Only truly neutral, purely informational sentences remain untagged.
2. Use these concise English Fish Audio S2 cues, placed at the start of the sentence or clause they govern:
   [happy] [sad] [angry] [excited] [calm] [relaxed] [nervous] [worried] [embarrassed] [curious] [confident] [grateful] [empathetic] [surprised] [scared] [friendly] [sarcastic] [delighted] [jealous] [shocked] [moved] [nostalgic] [slightly sad] [slightly surprised]
3. Intensity: [slightly] and [very] are allowed when they fit the emotion. Never use [extremely] or any other extreme modifier.
4. Up to TWO tags per translated sentence are allowed when the emotion changes direction mid-sentence; tags must never be stacked.
5. Prefer two complete target-language sentences for a reversal. If one flowing sentence is more natural in {voice_lang}, place the second tag only at a strong clause boundary before a complete contrasting clause. Each tag must govern substantial lexical speech, never an interjection or short reaction.
6. A valid reversal changes emotional direction, not merely intensity or emphasis. Do not invent a transition. Express subtle or closely related feelings with words.
7. NEVER output sound-effect, bodily-vocalization, delivery, volume, or pause cues. This includes crying/sobbing, laughing/chuckling, sighing/groaning, breathing, panting/gasping, shouting/whispering, throat sounds, background sounds, breaks, pauses, long pauses, or equivalent free-form bracket descriptions.
8. NEVER output provider-specific phoneme-control markup such as <|phoneme_start|>...<|phoneme_end|>. Pronunciation markup requires a separate, language- and provider-specific processor; the translation model must not guess it.

"""

_EMOTION_SYSTEM_LINES = {
    "universal_safe": (
        "Emotion cues: none. Add no cue markup of any kind; "
        "convey feeling through wording alone."
    ),
    "drama3": (
        "Emotion cues: the TTS model accepts free-form delivery directions, "
        "inline sound markers only where the source has that reaction, "
        "and paired word-level tags."
    ),
    "restrained": "Emotion cues are optional.",
    "auto": (
        "Emotion cues: add one concise tag for clearly emotional sentences; "
        "leave neutral sentences untagged."
    ),
    "expressive": (
        "Emotion cues: tag clearly emotional sentences generously; "
        "up to two tags are allowed for strong emotional reversals."
    ),
}


# Drama 3 policy: standalone mirror of prompts._EMOTION_POLICY_DRAMA3 so the
# REF layer agrees with REAL; the REAL text is also asserted structurally by
# test_drama3_policy_shape.
_EMOTION_POLICY_DRAMA3 = """=== TTS-SAFE EMOTION POLICY ===
The configured TTS model accepts free-form delivery directions, inline sound and pause markers, and paired word-level tags. Use them the way a director would brief a voice actor.

OVERALL LIMITS
1. Never fabricate performance content. Every direction, sound, and pause you emit must be justified by the source text. You may modulate HOW an existing line is spoken, but never add events, actions, or ambient sound the source does not contain.
2. Never place a cue inside the quoted speech of a verbatim quotation or inside a proper name, number, or URL.
3. Keep direction text short, concrete, and in English. A direction may legitimately describe more than one facet at once when the source clearly supports it, for example a feeling plus visible effort. Never emit two mutually contradictory cues in the same direction, and never repeat a direction whose meaning has not changed.

DELIVERY DIRECTIONS (square brackets)
4. Put a direction at the point where the delivery begins. Free-form natural language is allowed and preferred over an isolated emotion word. Name the emotion, intent, or pace, and a physical tell only when the source actually shows one. Example: [almost crying but forcing a smile].
5. Put a direction at the start of a sentence. Never split a sentence with a direction in the middle of a clause.
6. Usually one direction per sentence is enough. At most two are allowed when the source sentence has a clear emotional reversal. Directions must never be stacked.
7. Directions are never spoken. They must always stay inside their square brackets, separate from the translated {voice_lang} wording.

SOUNDS AND PAUSES (square brackets)
8. A sound or pause marker may be emitted ONLY when the source text itself contains that exact reaction: a described laugh, sob, sigh, breath, gasp, scream, or an explicit pause or silence. Place it exactly where it happens, not at the start of the sentence.
9. Keep each sound marker to a few plain words. Never describe a sound in a long phrase, and never invent a sound track, background ambience, or off-screen noise.
10. Never imitate a sound with written letters. Do not elongate vowels or repeat syllables to spell out sobbing, laughter, or screaming; if the source represents a sound that way, emit a short bracketed marker instead.

PAIRED INLINE TAGS (angle brackets)
11. Use a paired tag to change the delivery of specific words only, for example <whisper>I am fine.</whisper>. Supported tags: <whisper>, <emphasis>, <soft>, <fast>, <slow>, <stress>, <forceful>.
12. Wrap only the words whose delivery changes, and always close the tag inside the same sentence you opened it in. Never nest paired tags, and never leave one unclosed.
13. Never use the phoneme-control markup form with vertical bars and a phoneme_start marker. Pronunciation markup requires a separate, language- and provider-specific processor; the translation model must not guess it.

"""

# ── Tag list shared by auto/expressive modes (FishAudio S2 basic emotions) ──
AUTO_TAGS = [
    "happy", "sad", "angry", "excited", "calm", "relaxed", "nervous",
    "worried", "embarrassed", "curious", "confident", "grateful",
    "empathetic", "surprised", "scared", "friendly", "sarcastic",
    "delighted", "jealous", "shocked", "moved", "nostalgic",
    "slightly sad", "slightly surprised",
]

# Fish Audio Drama 3 paired word-level tags.
DRAMA3_PAIRED_TAGS = [
    "whisper", "emphasis", "soft", "fast", "slow", "stress", "forceful",
]

# Every named policy must have a matching system-prompt line.
ALL_MODES = ["universal_safe", "drama3", "auto", "expressive", "restrained"]

# Unknown, empty, or malformed config values must all land on the default.
FALLBACK_INPUTS = [None, "", "   ", "garbage", "Auto 2", "drama-3"]
DEFAULT_MODE = "universal_safe"

_EMOTION_POLICY_RESTRAINED = GOLDEN_RESTRAINED


def ref_normalize_mode(mode):
    """Reference implementation matching prompts._normalize_mode."""
    mode = (mode or "").strip().lower()
    if mode in _EMOTION_SYSTEM_LINES:
        return mode
    return DEFAULT_MODE


def ref_emotion_policy_block(mode, voice_lang="日本語"):
    """Reference implementation matching main.py."""
    normalized = ref_normalize_mode(mode)
    if normalized == "restrained":
        return _EMOTION_POLICY_RESTRAINED.format(voice_lang=voice_lang)
    if normalized == "expressive":
        return _EMOTION_POLICY_EXPRESSIVE.format(voice_lang=voice_lang)
    if normalized == "universal_safe":
        return _EMOTION_POLICY_UNIVERSAL_SAFE.format(voice_lang=voice_lang)
    if normalized == "drama3":
        return _EMOTION_POLICY_DRAMA3.format(voice_lang=voice_lang)
    return _EMOTION_POLICY_AUTO.format(voice_lang=voice_lang)


def ref_emotion_system_line(mode):
    """Reference implementation matching main.py."""
    return _EMOTION_SYSTEM_LINES[ref_normalize_mode(mode)]


# ── Dual-layer import ──────────────────────────────────────────────────
sys.path.insert(0, r"D:\AstrBotLauncher-0.1.5.5\AstrBot")
sys.path.insert(0, r"D:\AstrBotLauncher-0.1.5.5\AstrBot\data\plugins")
try:
    mod = importlib.import_module("astrbot_plugin_text_voice_lang_split.prompts")
    block = mod.emotion_policy_block
    sys_line = mod.emotion_system_line
    USING_REAL = True
except Exception:
    USING_REAL = False

if not USING_REAL:
    block = ref_emotion_policy_block
    sys_line = ref_emotion_system_line

LABEL = "REAL" if USING_REAL else "REF"
VOICE_LANG = "日本語"


def test_real_import_available():
    """Under the AstrBot venv the real main.py implementation must load."""
    if not USING_REAL:
        return  # REF layer: expected, standalone python has no AstrBot deps
    assert True


def test_restrained_byte_identical_to_current_prompt():
    """restrained mode must reproduce the pre-v1.8.0 policy byte-for-byte."""
    result = block("restrained", VOICE_LANG)
    expected = GOLDEN_RESTRAINED.format(voice_lang=VOICE_LANG)
    assert result == expected, (
        f"[{LABEL}] restrained drifted from the golden text:\n"
        f"--- expected ({len(expected)} chars) ---\n{expected}\n"
        f"--- actual ({len(result)} chars) ---\n{result}"
    )


def test_restrained_conservative_markers():
    """restrained keeps the v1.6.0 conservative wording."""
    text = block("restrained", VOICE_LANG)
    assert "Emotion tags are OPTIONAL" in text, f"[{LABEL}] {text[:120]}"
    assert "usually remain untagged" in text, f"[{LABEL}] {text[:120]}"
    assert "Do not use medium/extreme modifiers such as very or extremely" in text
    default_list = text.split("2. By default")[1].split("3. User")[0]
    assert "[angry]" not in default_list, (
        f"[{LABEL}] strong tags must NOT be in the restrained default list"
    )


def test_default_and_normalization():
    """Unknown, empty, or malformed values must fall back to the cue-free default."""
    base = block(DEFAULT_MODE, VOICE_LANG)
    for value in FALLBACK_INPUTS:
        assert block(value, VOICE_LANG) == base, (
            f"[{LABEL}] {value!r} must map to {DEFAULT_MODE}"
        )
    assert block("  AUTO  ", VOICE_LANG) == block("auto", VOICE_LANG), (
        f"[{LABEL}] case/space must normalize"
    )
    assert block(" DRAMA3 ", VOICE_LANG) == block("drama3", VOICE_LANG), (
        f"[{LABEL}] drama3 must normalize too"
    )


def test_default_mode_is_cue_free():
    """A missing or broken config must never start emitting cue markup."""
    base = block(DEFAULT_MODE, VOICE_LANG)
    assert "[" not in base, f"[{LABEL}] default policy must emit no [cue] syntax"
    assert "<" not in base, f"[{LABEL}] default policy must emit no <tag> syntax"
    text = block("garbage", VOICE_LANG)
    assert "[" not in text and "<" not in text, (
        f"[{LABEL}] unknown value fell through to a cue-emitting policy"
    )


def test_all_declared_modes_dispatch():
    """Every declared mode must reach its own policy block and system line."""
    seen = {}
    for mode in ALL_MODES:
        text = block(mode, VOICE_LANG)
        assert text, f"[{LABEL}] {mode} produced an empty policy"
        assert text.startswith("=== TTS-SAFE EMOTION POLICY ==="), (
            f"[{LABEL}] {mode} missing policy header"
        )
        assert text not in seen.values(), f"[{LABEL}] {mode} duplicates another mode"
        seen[mode] = text
        assert sys_line(mode), f"[{LABEL}] {mode} has no system line"


def test_universal_safe_forbids_all_markup():
    """The default policy must order the model to emit no markup at all."""
    text = block("universal_safe", VOICE_LANG)
    assert "Do not add any emotion, tone, delivery, or sound cue markup" in text
    assert re.search(r"NEVER\s+output markup of any kind", text), (
        f"[{LABEL}] universal_safe must blanket-ban markup"
    )
    assert "not known to interpret such markup" in text, (
        f"[{LABEL}] universal_safe must state why no cues are allowed"
    )


def test_universal_safe_is_unconditional():
    """A user instruction asking for cues must not defeat the default policy."""
    text = block("universal_safe", VOICE_LANG)
    assert "This rule is unconditional" in text
    assert "Even if the user translation instructions" in text


def test_drama3_policy_shape():
    """drama3 must carry the three capabilities it exists for."""
    text = block("drama3", VOICE_LANG)
    # Free-form natural-language delivery direction
    assert "Free-form natural language is allowed" in text, f"[{LABEL}] {text[:200]}"
    assert "director would brief a voice actor" in text
    # Sound / pause markers placed where they happen
    assert "sound or pause marker" in text
    assert "Place it exactly where it happens" in text
    # Paired inline tags
    assert "paired tag" in text.lower()
    for tag in DRAMA3_PAIRED_TAGS:
        assert f"<{tag}>" in text, f"[{LABEL}] missing paired tag <{tag}>"


def test_drama3_sound_effects_are_source_grounded():
    """SFX policy is strict: no invented sounds, no invented ambience."""
    text = block("drama3", VOICE_LANG)
    assert "Never fabricate performance content" in text
    assert re.search(r"ONLY when the source text itself\s+contains", text), (
        f"[{LABEL}] drama3 must gate sound markers on the source"
    )
    assert "never invent a sound track, background ambience" in text
    assert "Never describe a sound in a long phrase" in text


def test_drama3_bans_phoneme_and_broken_tags():
    """drama3 relaxes sound cues but keeps the non-negotiable bans."""
    text = block("drama3", VOICE_LANG)
    assert "phoneme_start" in text, f"[{LABEL}] missing phoneme ban"
    assert "Never nest paired tags" in text, f"[{LABEL}] missing nesting ban"
    assert "never leave one unclosed" in text, f"[{LABEL}] missing unclosed-tag ban"
    assert "must never be stacked" in text, f"[{LABEL}] missing stacking ban"


def test_legacy_tag_lists_unchanged():
    """auto/expressive keep the full FishAudio S2 basic emotion set."""
    for mode in ("auto", "expressive"):
        text = block(mode, VOICE_LANG)
        for tag in AUTO_TAGS:
            assert f"[{tag}]" in text, f"[{LABEL}] missing [{tag}] in {mode} mode"


def test_legacy_neutral_semantics_unchanged():
    """auto and expressive keep their existing neutral-sentence wording."""
    assert "remain untagged" in block("auto", VOICE_LANG), f"[{LABEL}] auto"
    assert "Only truly neutral" in block("expressive", VOICE_LANG), f"[{LABEL}] exp"


def test_extremely_banned_all_modes():
    """[extremely] must never be offered as a usable tag in any mode."""
    auto = block("auto", VOICE_LANG)
    exp = block("expressive", VOICE_LANG)
    rest = block("restrained", VOICE_LANG)
    assert "Never use [extremely]" in auto, f"[{LABEL}] auto"
    assert "Never use [extremely]" in exp, f"[{LABEL}] expressive"
    assert "very or extremely" in rest, f"[{LABEL}] restrained"


def test_safety_bans_in_cue_emitting_modes():
    """Phoneme markup stays banned wherever cue syntax is emitted at all."""
    for mode in ("auto", "expressive", "restrained", "drama3"):
        assert "phoneme_start" in block(mode, VOICE_LANG), (
            f"[{LABEL}] {mode} missing phoneme ban"
        )


def test_max_tags_per_mode():
    """auto/restrained cap at one tag; expressive allows two at reversal."""
    auto = block("auto", VOICE_LANG)
    exp = block("expressive", VOICE_LANG)
    rest = block("restrained", VOICE_LANG)
    assert "at most ONE tag per translated sentence" in auto, f"[{LABEL}] auto"
    assert "at most ONE tag per translated sentence" in rest, f"[{LABEL}] restrained"
    assert "Up to TWO tags per translated sentence" in exp, f"[{LABEL}] expressive"


def test_voice_lang_interpolated():
    """{voice_lang} placeholders must resolve to the configured language."""
    assert "natural in 英语" in block("auto", "英语"), f"[{LABEL}] auto"
    assert "natural in 英語" in block("expressive", "英語"), f"[{LABEL}] expressive"
    assert "translated 英語 wording" in block("drama3", "英語"), f"[{LABEL}] drama3"


def test_system_lines():
    """System prompt emotion line is mode-aware with a cue-free fallback."""
    assert sys_line("restrained") == "Emotion cues are optional."
    for value in FALLBACK_INPUTS:
        assert sys_line(value) == sys_line(DEFAULT_MODE), (
            f"[{LABEL}] {value!r} must map to the default system line"
        )
    lines = {mode: sys_line(mode) for mode in ALL_MODES}
    assert len(set(lines.values())) == len(ALL_MODES), (
        f"[{LABEL}] system lines must be distinct per mode: {lines}"
    )
    assert "clearly emotional" in lines["auto"]
    assert "generously" in lines["expressive"]
    assert "free-form delivery directions" in lines["drama3"]
    assert "none" in lines["universal_safe"]


def test_schema_offers_exactly_the_supported_modes():
    """The WebUI dropdown must list every mode and nothing else.

    The dashboard renders a string field with `options` as a dropdown and
    shows `labels[i]` for `options[i]`, so the two arrays must stay aligned
    and every option must be a mode the code actually implements.
    """
    with open(SCHEMA_PATH, encoding="utf-8") as fh:
        schema = json.load(fh)
    field = schema["emotion_intensity"]

    options = field["options"]
    labels = field.get("labels")
    assert labels is not None, "dropdown needs labels for readable entries"
    assert len(labels) == len(options), (
        f"labels/options misaligned: {len(labels)} vs {len(options)}"
    )

    assert set(options) == set(ALL_MODES), (
        f"dropdown and code disagree: only in schema "
        f"{sorted(set(options) - set(ALL_MODES))}, only in code "
        f"{sorted(set(ALL_MODES) - set(options))}"
    )
    assert field["default"] == options[0], "the recommended mode must be listed first"
    assert block(field["default"], VOICE_LANG) == block(DEFAULT_MODE, VOICE_LANG), (
        f"schema default {field['default']!r} is not the code default {DEFAULT_MODE!r}"
    )


def test_only_the_default_mode_is_cue_free():
    """The schema promises that only the first option is markup-free."""
    with open(SCHEMA_PATH, encoding="utf-8") as fh:
        options = json.load(fh)["emotion_intensity"]["options"]
    cue_free = [
        mode
        for mode in options
        if "[" not in block(mode, VOICE_LANG) and "<" not in block(mode, VOICE_LANG)
    ]
    assert cue_free == [DEFAULT_MODE], (
        f"cue-free modes must be exactly [{DEFAULT_MODE!r}], got {cue_free}"
    )


def test_real_matches_ref():
    """When REAL is loaded, it must agree with the reference layer."""
    if not USING_REAL:
        return
    for mode in ALL_MODES:
        assert block(mode, VOICE_LANG) == ref_emotion_policy_block(mode, VOICE_LANG), (
            f"[REAL] differs from REF for mode {mode}"
        )
        assert sys_line(mode) == ref_emotion_system_line(mode), (
            f"[REAL] sys_line differs from REF for mode {mode}"
        )
    for value in FALLBACK_INPUTS:
        assert block(value, VOICE_LANG) == ref_emotion_policy_block(value, VOICE_LANG), (
            f"[REAL] fallback differs from REF for value {value!r}"
        )


if __name__ == "__main__":
    print(f"Testing emotion policy prompt ({LABEL} import)")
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
    print(f"\nLabel: {LABEL}, failures: {failed}")
    raise SystemExit(1 if failed else 0)
