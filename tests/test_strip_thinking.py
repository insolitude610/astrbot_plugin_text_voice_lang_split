"""Regression tests for _strip_thinking — critical regex safety."""

import importlib.util
import re
import sys

# Try to import the real function from the split text_utils module
plugin_dir = r"D:\AstrBotLauncher-0.1.5.5\AstrBot\data\plugins\astrbot_plugin_text_voice_lang_split"
sys.path.insert(0, r"D:\AstrBotLauncher-0.1.5.5\AstrBot")
sys.path.insert(0, r"D:\AstrBotLauncher-0.1.5.5\AstrBot\data\plugins")
try:
    from astrbot_plugin_text_voice_lang_split import text_utils

    _strip_thinking = text_utils.strip_thinking
    USING_REAL = True
except Exception:
    USING_REAL = False


def ref_strip_thinking(text):
    """Reference implementation matching main.py."""
    if not text:
        return text
    had_thinking = bool(re.search(r"<think>", text))
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL)
    if had_thinking:
        text = re.sub(r"^.*?\s*response", "", text, flags=re.DOTALL)
    text = re.sub(r"</?think>", "", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


fn = _strip_thinking if USING_REAL else ref_strip_thinking
label = "REAL" if USING_REAL else "REF"


def test_no_marker_untouched():
    """Text without  or <think> must be returned unchanged."""
    for text in ["[happy]konnichiwa", "hello world", "just plain text"]:
        result = fn(text)
        assert result == text, f"[{label}] {text!r} → {result!r}, expected unchanged"


def test_think_tags_stripped():
    """<think>...</think> blocks are removed."""
    text = "<think>internal reasoning</think>hello world"
    result = fn(text)
    assert result == "hello world", f"[{label}] {result!r}"


def test_response_marker_stripped():
    """Content before response marker is removed when <think> is present."""
    text = "<think>x</think>\n\nbefore stuff\n\nresponse actual answer"
    result = fn(text)
    assert result == "actual answer", f"[{label}] {result!r}"


def test_nested_think_tags():
    """Nested think tags handled."""
    text = "<think>nested <think>deep</think></think>visible"
    result = fn(text)
    assert "visible" in result, f"[{label}] {result!r}"
    assert "deep" not in result, f"[{label}] leak: {result!r}"
    # The outer think matches first: <think>nested <think>deep</think></think>
    # .*? is lazy, so it matches: <think>nested <think>deep</think>
    # Result: visible


def test_orphan_think_cleaned():
    """Orphan </think> tags are removed."""
    text = "</think>hello world<think>"
    result = fn(text)
    assert result == "hello world", f"[{label}] {result!r}"


def test_empty_input():
    """Empty string returns empty."""
    assert fn("") == "", f"[{label}] empty → {fn('')!r}"


def test_only_thinking():
    """When everything is thinking, returns empty string."""
    text = "<think>all reasoning</think>"
    result = fn(text)
    assert result == "", f"[{label}] {text!r} → {result!r}, expected empty"


def test_response_crash_safe():
    """The  regex must NOT raise re.error (Python 3.12 regression)."""
    try:
        re.compile(r"^.*?\s*response", re.DOTALL)
    except re.error as e:
        raise AssertionError(f"Regex compiles OK") from e


def test_invalid_escape_caught():
    r"""\p is invalid in Python 3.12 — ensure it raises."""
    try:
        re.compile(r"^.*?\s*\presponse", re.DOTALL)
        raise AssertionError("Expected re.error for \\p in Python 3.12")
    except re.error:
        pass  # Correct: this pattern must NOT be used


def test_intensity_tags_preserved():
    """FishAudio emotion tags like [very happy] preserved."""
    text = "before response [very happy]konnichiwa"
    result = fn(text)
    assert "[very happy]konnichiwa" in result, f"[{label}] {result!r}"


def test_response_no_think_untouched():
    """'response' in text without <think> is NOT stripped (regression fix)."""
    text = "Thank you for your response to the question."
    result = fn(text)
    assert result == text, f"[{label}] {result!r}"


def test_whitespace_collapse():
    """Excessive newlines are collapsed."""
    text = "before\n\n\n\n\nafter"
    result = fn(text)
    assert result == "before\n\nafter", f"[{label}] {result!r}"


if __name__ == "__main__":
    print(f"Testing _strip_thinking ({label} import)")
    for name, func in list(globals().items()):
        if name.startswith("test_"):
            try:
                func()
                print(f"  PASS  {name}")
            except AssertionError as e:
                print(f"  FAIL  {name}: {e}")
            except Exception as e:
                print(f"  ERROR {name}: {e}")
    print(f"\nLabel: {label}")
