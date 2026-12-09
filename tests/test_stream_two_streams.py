"""Regression tests for the 2026-12-03 missing-voice + duplicate pair.

WHY THIS FILE WAS REWRITTEN TWICE (2026-12-04)
----------------------------------------------
v1 imported `_restates_earlier_reply` and used a `_tvls_tool_step_had_text` extra.
Neither exists in `main.py` — they belonged to a fix attempt rolled back before
completion, so the suite died at import and could gate nothing.

v2 (mine) then modelled the duplicate as TWO `send_streaming` calls. That premise
was false and the suite would have blessed production-dead code. On AstrBot 4.30
a whole turn is ONE `send_streaming` call:

  * `InternalAgentSubStage.process` calls `present_turn(...)` once
    (internal.py:173) and hands that single generator to the event at
    internal.py:192-198;
  * the tool boundary is yielded *inside* that stream as
    `MessageChain(chain=[], type="break")` (agent_output.py:296-297);
  * `qq_official` closes the current bubble on `break` and opens a new one
    (qqofficial_message_event.py:381-397) — that is why the user sees two
    messages while the plugin sees ONE filtered pass.

So the restatement arrives in the SAME `_filtered` call, after a `break`, with
`delivered` intact. The fixtures below model that production shape. A
second-call variant is kept only as a compatibility case.

Confirmed defects (astrbot.log, 2026-12-03):

  1. NO VOICE. `event.send_streaming` is resolved+invoked at
     respond/stage.py:301 during RespondStage, but the plugin reassigns it
     (main.py `on_llm_request`) from a BACKGROUND turn task
     (agent/runtime.py:445). Rebinding cannot wrap an already-invoked
     coroutine, so the wrapper — the only path that ever produced audio here
     (66/66 "Voice ready" lines) — never runs on 4.30.

  2. DUPLICATE TEXT. The model writes the reply in the step that calls
     `tvls_send_voice`, then writes it again after the tool result.

Run: & "D:\\AstrBotLauncher-0.1.5.5\\AstrBot\\venv\\Scripts\\python.exe" tests\\test_stream_two_streams.py
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

# The suite ships inside the plugin package. Putting the *package directory's*
# parent first means the modules imported below are the ones next to this file,
# not whatever copy happens to be installed live (README §5.1).
_HERE = Path(__file__).resolve()
sys.path.insert(0, r"D:\AstrBotLauncher-0.1.5.5\AstrBot")
sys.path.insert(0, str(_HERE.parents[2]))

from astrbot_plugin_text_voice_lang_split import voice_utils  # noqa: E402
from astrbot_plugin_text_voice_lang_split.main import (  # noqa: E402
    TextVoiceLangSplit,
    _bounded_edit_distance,
)

from astrbot.core.message.components import Plain  # noqa: E402
from astrbot.core.message.message_event_result import MessageChain  # noqa: E402

# The real duplicate pair measured in conversation 54 on 2026-12-03.
# difflib ratio 0.619 — a paraphrase, NOT a verbatim copy.
_DUP_A = "商场一般十点才开门呢，外面冷，主人先去旁边的便利店或者肯德基坐会儿喝杯热的暖暖身子喵~"
_DUP_B = "商场一般要十点才开门呢，主人先去旁边便利店买杯热豆浆暖暖手，跟朋友慢慢等就好了喵~"

# Legitimate intro -> tool -> answer. Same structure as the duplicate, but the
# second text is new information, and it is *more* similar to the first than the
# real duplicate is (ratio 0.640 vs 0.619). Any similarity threshold that drops
# the measured duplicate also drops this, which is why structure alone cannot be
# the whole rule.
_NEW_A = "商场十点开门喵~"
_NEW_B = "商场十点开门啦，主人现在去刚好喵~"

# A second legitimate pair, deliberately high-overlap.
_LONG_A = "主人稍等，我去查一下今天的天气喵~"
_LONG_B = "查到了，今天下午有雨，主人记得带伞喵~"

# The real NEAR-verbatim duplicate measured in conversation 54 on 2026-12-09
# 14:06 (seq 1148/1150). One character differs (撕 -> 抠), edit distance 1,
# difflib ratio 0.983. It is neither a prefix nor a suffix of A, which is why
# the prefix/suffix rules missed it and the user read the sentence twice.
_NEAR_A = (
    "看着像是指甲边缘受挤压或者打机磕到了，导致甲板和肉肉有点轻微剥离进空气发白了，"
    "主人千万别手欠去撕它，等长长剪掉就好啦喵~"
)
_NEAR_B = (
    "看着像是指甲边缘受挤压或者打机磕到了，导致甲板和肉肉有点轻微剥离进空气发白了，"
    "主人千万别手欠去抠它，等长长剪掉就好啦喵~"
)

_BREAK = MessageChain(chain=[], type="break")


class FakeEvent:
    """Minimal AstrMessageEvent stand-in covering the extras + send API."""

    def __init__(self) -> None:
        self._extras: dict = {}
        self.unified_msg_origin = "test:private:1"
        self.send_streaming = None
        self.received: list[str] = []
        self.break_count = 0

    def get_extra(self, key, default=None):
        return self._extras.get(key, default)

    def set_extra(self, key, value):
        self._extras[key] = value

    def track_temporary_local_file(self, path):  # noqa: D102 - no-op on purpose
        return None


def build_plugin() -> TextVoiceLangSplit:
    """Construct the plugin without running __init__ (no live Context needed)."""
    plugin = TextVoiceLangSplit.__new__(TextVoiceLangSplit)
    plugin.context = None
    plugin._streaming_texts = {}
    plugin._filter_patterns = []
    plugin._tts_semaphore = None
    plugin._bg_tasks = set()
    plugin._terminated = False
    plugin._persona_api_warned = False
    plugin.config = {"enable_llm_voice_tool": True, "tts_max_chars": 999}
    return plugin


def turn_stream(*, text_a: str, text_b: str | None = None):
    """The production shape: ONE generator holding text A, a break, then text B."""

    async def _gen():
        yield MessageChain(chain=[Plain(text=text_a)])
        if text_b is not None:
            yield _BREAK
            yield MessageChain(chain=[Plain(text=text_b)])

    return _gen()


def prepare(event: FakeEvent, plugin: TextVoiceLangSplit) -> None:
    """Install a recording `original`, then let the plugin wrap it.

    The production wrapper captures `original = event.send_streaming` at install
    time and later calls `await original(_filtered(stream))`, so the recorder must
    be in place *before* the install hook runs.
    """

    async def _recorder(stream, *a, **kw):
        async for chain in stream:
            if chain.type == "break":
                event.break_count += 1
                event.received.append("<break>")
                continue
            event.received.append(chain.get_plain_text())

    event.send_streaming = _recorder

    async def _install():
        req = type("R", (), {"system_prompt": "", "contexts": []})()
        with patch.object(
            TextVoiceLangSplit,
            "_capture_translation_context",
            new=AsyncMock(return_value=None),
        ):
            await plugin.on_llm_request(event, req)

    asyncio.run(_install())


def drive(
    event: FakeEvent,
    stream,
    *,
    voice_requested: bool,
    tool_step_had_text: bool = False,
):
    """Push the turn's single stream through the installed wrapper."""
    if voice_requested:
        event.set_extra("_tvls_voice_requested", True)
    if tool_step_had_text:
        event.set_extra("_tvls_tool_step_had_text", True)

    async def _run():
        wrapped = event.send_streaming
        with patch.object(
            voice_utils, "send_streaming_follow_up", new=AsyncMock()
        ) as follow_up:
            await wrapped(stream)
        return follow_up

    return asyncio.run(_run())


def _turn(
    *,
    text_a,
    text_b=None,
    voice_requested=True,
    tool_step_had_text=False,
    seeded_voice_text=None,
):
    """Drive one turn through the installed wrapper.

    `seeded_voice_text` models `on_llm_response`, which seeds
    `_streaming_texts[umo]` with the turn's final response before the stream
    exhausts. Without it a fixture cannot represent "the wrapper dropped its own
    segment but the turn still has text to voice" — the case the preservation
    test needs.
    """
    plugin = build_plugin()
    event = FakeEvent()
    if seeded_voice_text is not None:
        plugin._streaming_texts[event.unified_msg_origin] = seeded_voice_text
    prepare(event, plugin)
    follow_up = drive(
        event,
        turn_stream(text_a=text_a, text_b=text_b),
        voice_requested=voice_requested,
        tool_step_had_text=tool_step_had_text,
    )
    return event, follow_up


def _texts(event: FakeEvent) -> list[str]:
    return [item for item in event.received if item != "<break>"]


def _spoken_text(follow_up, event: FakeEvent) -> str:
    """The text the turn-end follow-up would speak, from its recorded call."""
    args = follow_up.await_args
    assert args is not None, "send_streaming_follow_up was never awaited"
    # The plugin passes the accumulated streaming text as a dict keyed by umo.
    streaming_texts = args.args[4] if len(args.args) > 4 else None
    if isinstance(streaming_texts, dict):
        return streaming_texts.get(event.unified_msg_origin, "")
    return ""


# ── defect 1: the wrapper must be installed, and must run ───────────────────


def test_on_llm_request_installs_a_wrapper_over_send_streaming():
    """The plugin must replace send_streaming; without it no voice is possible."""
    plugin = build_plugin()
    event = FakeEvent()

    async def _original(stream, *a, **kw):  # pragma: no cover - never called
        return None

    event.send_streaming = _original

    async def _install():
        req = type("R", (), {"system_prompt": "", "contexts": []})()
        with patch.object(
            TextVoiceLangSplit,
            "_capture_translation_context",
            new=AsyncMock(return_value=None),
        ):
            await plugin.on_llm_request(event, req)

    asyncio.run(_install())
    assert event.send_streaming is not _original, (
        "on_llm_request did not replace event.send_streaming"
    )
    assert getattr(event, "_tvls_stream_patched", False) is True


def test_wrapper_delivers_the_stream_text_to_the_original():
    """The wrapper must not swallow the reply it is only observing."""
    event, _ = _turn(text_a=_DUP_A)
    assert _texts(event) == [_DUP_A], event.received


def test_wrapper_forwards_the_break_marker():
    """Segment boundaries must survive: the adapter needs them to split bubbles."""
    event, _ = _turn(text_a=_DUP_A, text_b=_DUP_B)
    assert event.break_count == 1, f"break not forwarded: {event.received!r}"


def test_wrapper_runs_the_voice_follow_up_once_for_the_turn():
    """The streaming follow-up is the only path that ever produced audio."""
    _, follow_up = _turn(text_a=_DUP_A)
    assert follow_up.await_count == 1, (
        "send_streaming_follow_up was not called once for the turn"
    )


# ── defect 2: what the delivery layer can and cannot do about a restatement ──


def test_measured_paraphrase_duplicate_is_NOT_dropped_and_that_is_expected():
    """The measured duplicate pair is a PARAPHRASE, and the delivery layer
    deliberately does not drop it.

    This replaces an earlier version of this test that asserted the opposite and
    therefore failed forever. The measured data says a suppressor here cannot
    work:

      * equality / prefix rules drop 0 of the 6 real duplicates
        (their shared heads are 4, 4, 1, 18, 3, 5 characters);
      * a similarity rule low enough to catch them (>= 0.382) also drops
        legitimate replies — 3 of 52 measured legitimate pairs score at or
        above that floor, and the most similar legitimate pair (0.411) is
        ABOVE the lowest real duplicate (0.382).

    So a green "dropped the paraphrase" assertion could only be achieved by
    deleting text the user may have needed. The plugin accepts the duplicate
    and documents it instead. Prevention has to happen earlier: either in the
    protocol (call-first, so the reply lands in the final tool-free step) or in
    the framework (stop converting an ordered-silence empty completion into a
    provider fallback).

    What this test DOES pin: the duplicate reaches the user unmodified, i.e. the
    plugin never silently truncates it.
    """
    event, _ = _turn(
        text_a=_DUP_A,
        text_b=_DUP_B,
        voice_requested=True,
        tool_step_had_text=True,
    )
    assert _texts(event) == [_DUP_A, _DUP_B], (
        "the duplicate should pass through intact; truncating it would mean the "
        f"plugin deleted user-visible text (got {event.received!r})"
    )


# ── the NEAR-verbatim restatement: the shape the delivery layer CAN drop ────
#
# v1.13.9 rejected a delivery-layer fix because a SIMILARITY threshold cannot
# separate a restatement from a legitimate follow-up (0.382 vs 0.411). That
# rejection stands for paraphrases. It does not apply to a near-copy: edit
# distance across the 27 measured pairs is 0-1 for every restatement and 13+ for
# every genuinely different segment. These tests pin the narrow rule.


def test_near_verbatim_restatement_is_dropped():
    """The 2026-12-09 duplicate: one changed character is still a duplicate.

    Production evidence: `Streaming wrapper finished (delivered_chars=120)` for
    a 60-character reply, i.e. both copies reached the user in one bubble.
    """
    event, _ = _turn(text_a=_NEAR_A, text_b=_NEAR_B, voice_requested=True)
    assert _texts(event) == [_NEAR_A], (
        "the near-verbatim restatement reached the user twice: "
        f"{event.received!r}"
    )


def test_near_verbatim_drop_keeps_the_turn_voiced():
    """Dropping the restatement must not leave the turn mute.

    It also restores the voice: the duplicate pushed a 60-character reply over
    the 98-character cap (`Streaming voice skipped (too_long: 118/98 chars)`),
    so the fix is what makes the audio possible again.
    """
    event, follow_up = _turn(
        text_a=_NEAR_A,
        text_b=_NEAR_B,
        voice_requested=True,
        seeded_voice_text=_NEAR_A,
    )
    assert follow_up.await_count == 1
    spoken = _spoken_text(follow_up, event)
    assert spoken.strip() == _NEAR_A, (
        "the voice source must be the reply the user actually read "
        f"(got {spoken!r})"
    )


def test_three_changed_characters_are_not_treated_as_a_restatement():
    """The rule is bounded at `_MAX_NEAR_DUP_EDITS`; 3 edits must pass through.

    The measured gap is 1 vs 13, so 3 is still inside the safe margin — it is
    not a measured shape, and this pins that the bound is a real bound rather
    than "anything vaguely similar".
    """
    subtly_different = _NEAR_A.replace("指甲", "甲板").replace("轻微", "轻轻")
    assert _bounded_edit_distance(_NEAR_A, subtly_different, 9) == 3, (
        "fixture must be exactly 3 edits away for this test to mean anything"
    )
    event, _ = _turn(text_a=_NEAR_A, text_b=subtly_different, voice_requested=True)
    assert _texts(event) == [_NEAR_A, subtly_different], (
        f"a 3-edit segment was dropped as a restatement: {event.received!r}"
    )


def test_edit_distance_bound_reports_too_far_instead_of_the_real_distance():
    assert _bounded_edit_distance("abc", "abc", 2) == 0
    assert _bounded_edit_distance("abc", "abd", 2) == 1
    assert _bounded_edit_distance("abc", "abcdefgh", 2) == 3, (
        "a distance beyond the bound must be reported as bound + 1"
    )


def test_legitimate_intro_then_answer_survives():
    """Same structure, higher similarity than the real duplicate — must survive.

    `_NEW_B` scores 0.640 against `_NEW_A` while the measured duplicate scores
    0.619, so a similarity threshold tuned to drop the duplicate would eat this.
    This is the counterexample that forbids a fuzzy suppressor.
    """
    event, _ = _turn(
        text_a=_NEW_A,
        text_b=_NEW_B,
        voice_requested=True,
        tool_step_had_text=True,
    )
    assert _texts(event) == [_NEW_A, _NEW_B], (
        f"a legitimate intro->answer was dropped: {event.received!r}"
    )


def test_healthy_turn_keeps_both_segments():
    """A turn whose tool step carried no text is never a duplicate."""
    event, _ = _turn(
        text_a=_LONG_A,
        text_b=_LONG_B,
        voice_requested=True,
        tool_step_had_text=False,
    )
    assert _texts(event) == [_LONG_A, _LONG_B], event.received


# ── voice must survive a dropped segment ────────────────────────────────────


def test_voice_text_survives_a_dropped_post_tool_segment():
    """Dropping the restatement must not leave the turn mute.

    Production seeds `_streaming_texts[umo]` from `on_llm_response` before the
    stream exhausts. If the wrapper then drops its own whole segment, the naive
    "replace with what I forwarded" logic pops the seeded text and the follow-up
    is called with an empty string — the voice gate refuses it
    (`voice_utils.voice_gate_text` -> "empty"), converting a duplicate into
    silence. Silence is a worse user-visible outcome than the duplicate.

    This pins the preservation rule: a drop may never EMPTY the voice source.
    """
    event, follow_up = _turn(
        text_a=_DUP_A,
        text_b=_DUP_B,
        voice_requested=True,
        tool_step_had_text=True,
        # What on_llm_response would have seeded for this turn.
        seeded_voice_text=_DUP_A,
    )
    assert follow_up.await_count == 1
    spoken = _spoken_text(follow_up, event)
    assert spoken.strip(), (
        "the turn would be voiced from an empty string; the delivered text must "
        f"stay the voice source (got {spoken!r})"
    )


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
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  FAIL  {name}: {exc}")
    print(f"\nTwo-stream regression: {total - failed}/{total} passed, {failed} failures")
    raise SystemExit(1 if failed else 0)
