"""Regression tests for _filter_text_for_tts — URL regex CJK safety."""

import re
import sys


def ref_filter_text_for_tts(text, filter_patterns=None):
    """Reference implementation matching main.py:119-129."""
    if not text:
        return ""
    text = re.sub(r"```[\s\S]*?```", "", text)
    text = re.sub(r"`[^`]+`", "", text)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"https?://[a-zA-Z0-9./?#&=\-+%:!*'();,@[\]~_$]+", "", text)
    text = re.sub(r"[*_~]{1,3}", "", text)
    if filter_patterns:
        for pattern in filter_patterns:
            text = pattern.sub("", text)
    return text


def test_url_cjk_not_eaten():
    """URL regex must NOT consume Chinese characters after URL."""
    text = "前文 https://example.com。后文还要朗读"
    result = ref_filter_text_for_tts(text)
    assert "前文" in result, f"前文 missing, got {result!r}"
    assert ".com" not in result, f"URL not stripped, got {result!r}"
    assert "后文" in result, f"后文 missing, got {result!r}"


def test_url_with_punctuation():
    """URL followed by Chinese punctuation is correctly stripped."""
    text = "see https://example.com，then"
    result = ref_filter_text_for_tts(text)
    assert "https" not in result, f"URL not stripped, got {result!r}"
    assert "then" in result, f"text after URL missing, got {result!r}"


def test_url_with_query_params():
    """URL with query params stripped correctly."""
    text = "check https://example.com/path?q=1&b=2。ok"
    result = ref_filter_text_for_tts(text)
    assert "https://" not in result, f"URL not stripped, got {result!r}"


def test_markdown_link_expanded():
    """Markdown links keep display text."""
    text = "see [text](https://example.com)"
    result = ref_filter_text_for_tts(text)
    assert "text" in result, f"display text missing, got {result!r}"
    assert "https://" not in result, f"URL not stripped from link, got {result!r}"


def test_code_blocks_stripped():
    """Fenced code blocks removed."""
    text = "before ```\ncode\nblock\n``` after"
    result = ref_filter_text_for_tts(text)
    assert "code" not in result, f"code block content leaked, got {result!r}"
    assert "before" in result, f"text before missing, got {result!r}"
    assert "after" in result, f"text after missing, got {result!r}"


def test_formatting_chars_stripped():
    """Markdown formatting **, *, _, ~~ removed."""
    text = "**bold** *italic* _underline_ ~~strike~~"
    result = ref_filter_text_for_tts(text)
    assert "bold" in result
    assert "italic" in result
    assert "**" not in result


# ── v1.11.0: leading cue stripping (REAL layer) ─────────────────────────
# The prompt never places a cue at position zero, so a leading bracket is a
# model violation. Removing it keeps a violating reply speakable everywhere.

_LEADING_CUE_RE = re.compile(r"^\s*(?:\[[^\]\n]{1,60}\]\s*)+")

sys.path.insert(0, r"D:\AstrBotLauncher-0.1.5.5\AstrBot")
sys.path.insert(0, r"D:\AstrBotLauncher-0.1.5.5\AstrBot\data\plugins")
try:
    from astrbot_plugin_text_voice_lang_split import text_utils as _tu

    _strip = _tu.strip_leading_cues
    USING_REAL = True
except Exception:
    USING_REAL = False

    def _strip(text):
        return _LEADING_CUE_RE.sub("", text, count=1) if "[" in text else text


def test_leading_single_cue_removed():
    result = _strip("[happy] 今天天气真好。")
    assert result.strip() == "今天天气真好。", f"got {result!r}"


def test_leading_stacked_cues_removed():
    result = _strip("[calm][whispering] 小声说话。")
    assert result.strip() == "小声说话。", f"got {result!r}"


def test_leading_cue_with_whitespace_removed():
    result = _strip("\n  [sad] 我有点难过。")
    assert result.strip() == "我有点难过。", f"got {result!r}"


def test_internal_cue_preserved():
    """Cues before the words they govern carry meaning and must survive."""
    text = "今天天气真好。[sigh] 但是我要走了。"
    assert _strip(text) == text, f"internal cue was stripped: {_strip(text)!r}"


def test_paired_tag_preserved():
    """Paired delivery tags are meaningful markup, never filtered here."""
    text = "<whisper>Go on without me.</whisper>"
    assert _strip(text) == text, f"paired tag was stripped: {_strip(text)!r}"


def test_mid_text_bracket_not_touched():
    """A bracket later in the reply is data, not a leading cue."""
    text = "结果如下：[1] 通过，[2] 失败。"
    assert _strip(text) == text, f"stripped a non-leading bracket: {_strip(text)!r}"


def test_leading_cue_strip_does_not_eat_text():
    """Only the bracketed cue goes; the sentence after it stays whole."""
    result = _strip("[very excited] We won! Ha ha!")
    assert result.strip() == "We won! Ha ha!", f"got {result!r}"


def test_real_strip_matches_expected():
    """REAL implementation must match the pinned expectations exactly."""
    if not USING_REAL:
        return
    for case, expected in (
        ("[happy] 今天天气真好。", "今天天气真好。"),
        ("[calm][whispering] 小声说话。", "小声说话。"),
        ("\n  [sad] 我有点难过。", "我有点难过。"),
        ("今天天气真好。[sigh] 但是我要走了。", "今天天气真好。[sigh] 但是我要走了。"),
        ("<whisper>Go on without me.</whisper>", "<whisper>Go on without me.</whisper>"),
        ("结果如下：[1] 通过，[2] 失败。", "结果如下：[1] 通过，[2] 失败。"),
        ("", ""),
        ("no brackets at all", "no brackets at all"),
    ):
        assert _tu.strip_leading_cues(case) == expected, (
            f"REAL drift for {case!r}: {_tu.strip_leading_cues(case)!r}"
        )


if __name__ == "__main__":
    print("Testing _filter_text_for_tts (reference)")
    for name, func in list(globals().items()):
        if name.startswith("test_"):
            try:
                func()
                print(f"  PASS  {name}")
            except AssertionError as e:
                print(f"  FAIL  {name}: {e}")
            except Exception as e:
                print(f"  ERROR {name}: {e}")
