"""Tests for the benign "the model stayed silent" tail filter.

Background: in voice-tool mode the model is *instructed* to stay silent after
`tvls_send_voice`. When it obeys, the final completion is empty, AstrBot's
provider raises `EmptyModelOutputError` internally, and the runner turns the
exhausted candidate list into ONE of two user-visible terminal texts:

  * `All available chat models are unavailable.`  (the swallow-then-exhaust path)
  * `All chat models failed: EmptyModelOutputError: ...`  (the escape path)

Both are our own protocol being reported as a failure, so the plugin drops
exactly those. Every other `All chat models failed: <ExcType>` is a REAL failure
and must stay visible.

v1.13.3 matched those two texts with a plain substring test, which never fired
in production (0 occurrences) because the strings it looked for
(`EmptyModelOutputError` / `no usable output`) are not on the terminal path.
v1.13.4 replaces it with a WHOLE-CHAIN, all-`Plain`, anchored match: a chain
that carries any body text — in the same `Plain` or a preceding one — can never
match, so the filter can never delete a user's reply.

Run: & "D:\\AstrBotLauncher-0.1.5.5\\AstrBot\\venv\\Scripts\\python.exe" tests\\test_benign_error_filter.py
"""

import sys

sys.path.insert(0, r"D:\AstrBotLauncher-0.1.5.5\AstrBot")
sys.path.insert(0, r"D:\AstrBotLauncher-0.1.5.5\AstrBot\data\plugins")

from astrbot.api.event import MessageChain  # noqa: E402
from astrbot.core.message.components import Image, Plain, Record  # noqa: E402
from astrbot_plugin_text_voice_lang_split.main import (  # noqa: E402
    _delivered_text_extra,
    _is_benign_empty_tail,
    _should_swallow_empty_tail,
)


class MockEvent:
    """Minimal extras carrier (the gate only reads get_extra)."""

    def __init__(self):
        self._extras = {}

    def get_extra(self, key, default=None):
        return self._extras.get(key, default)

    def set_extra(self, key, value):
        self._extras[key] = value

# ── the two reachable benign terminal texts ─────────────────────────

BENIGN_EXHAUSTED = "LLM 响应错误: All available chat models are unavailable."
BENIGN_BARE = "All available chat models are unavailable."
BENIGN_EMPTY_OUTPUT = (
    "LLM 响应错误: All chat models failed: EmptyModelOutputError: OpenAI "
    "completion has no usable output. response_id=msg_01, finish_reason=stop"
)
BENIGN_NO_USABLE = "OpenAI completion has no usable output. response_id=msg_01"

# ── real failures actually observed in production (must stay visible) ─

REAL_FAILURES = (
    "LLM 响应错误: All chat models failed: APIConnectionError: Connection error.",
    "LLM 响应错误: All chat models failed: APITimeoutError: Request timed out.",
    "LLM 响应错误: All chat models failed: PermissionDeniedError: Error code: 403",
    "LLM 响应错误: All chat models failed: InternalServerError: Error code: 500",
    "LLM 响应错误: All chat models failed: RateLimitError: Error code: 429",
)


def _chain(text: str):
    return MessageChain().message(text)


def _swallow(text: str, *, requested=True, delivered="主人晚上好喵~"):
    return _should_swallow_empty_tail(
        _chain(text),
        voice_requested=requested,
        delivered_text=delivered,
    )


# ── predicate: the family is swallowed ─────────────────────────────


def test_matches_the_exhausted_terminal_text():
    assert _is_benign_empty_tail(_chain(BENIGN_EXHAUSTED))


def test_matches_the_bare_terminal_text():
    assert _is_benign_empty_tail(_chain(BENIGN_BARE))


def test_matches_the_empty_model_output_text():
    assert _is_benign_empty_tail(_chain(BENIGN_EMPTY_OUTPUT))


def test_matches_the_no_usable_output_text():
    assert _is_benign_empty_tail(_chain(BENIGN_NO_USABLE))


def test_matches_a_raw_component_list():
    assert _is_benign_empty_tail([Plain(text=BENIGN_EXHAUSTED)])


# ── predicate: everything else is kept ────────────────────────────


def test_keeps_every_real_failure():
    for text in REAL_FAILURES:
        assert not _is_benign_empty_tail(_chain(text)), text


def test_keeps_a_normal_reply():
    assert not _is_benign_empty_tail(_chain("主人晚上好喵~"))


def test_keeps_empty_and_none_chains():
    assert not _is_benign_empty_tail(MessageChain())
    assert not _is_benign_empty_tail(None)
    assert not _is_benign_empty_tail([])


def test_keeps_a_whitespace_only_chain():
    assert not _is_benign_empty_tail(_chain("   \n\t "))


def test_keeps_body_text_plus_tail_in_the_same_plain():
    """The reply-preserving shape: the tail must never cost the body."""
    mixed = f"好的喵。{BENIGN_EXHAUSTED}"
    assert not _is_benign_empty_tail(_chain(mixed))
    suffixed = f"{BENIGN_EXHAUSTED}这说明所有模型都挂了"
    assert not _is_benign_empty_tail(_chain(suffixed))


def test_keeps_a_tail_after_a_preceding_plain():
    chain = MessageChain()
    chain.chain = [Plain(text="提示："), Plain(text=BENIGN_EXHAUSTED)]
    assert not _is_benign_empty_tail(chain)


def test_keeps_a_tail_inside_a_paragraph():
    chain = MessageChain()
    chain.chain = [Plain(text="主人晚上好喵~"), Plain(text=BENIGN_EXHAUSTED)]
    assert not _is_benign_empty_tail(chain)


def test_keeps_a_chain_that_carries_media():
    """All-`Plain` is required: a chain with an image is never swallowed."""
    for media in (
        Image(file="a.png"),
        Record(file="a.wav", url="a.wav"),
    ):
        chain = MessageChain()
        chain.chain = [Plain(text=BENIGN_EXHAUSTED), media]
        assert not _is_benign_empty_tail(chain), type(media).__name__
        chain2 = MessageChain()
        chain2.chain = [media, Plain(text=BENIGN_EXHAUSTED)]
        assert not _is_benign_empty_tail(chain2), type(media).__name__


def test_keeps_a_tail_with_a_trailing_sentence():
    """Trailing extra text keeps it: anchoring is deliberately strict."""
    assert not _is_benign_empty_tail(_chain(f"{BENIGN_BARE}\n作者：系统"))


def test_does_not_match_a_near_miss_suffix():
    assert not _is_benign_empty_tail(_chain("All available chat models are unavailablex"))


def test_keeps_other_providers_empty_output_wording():
    """Only the two reachable terminal texts are on the family.

    Anthropic/Gemini/Responses word this differently and their text never
    reaches the user unwrapped by the runner, so it stays visible.
    """
    for text in (
        "Anthropic completion has no usable output.",
        "Gemini completion has no usable output.",
        "Responses API returned no usable output.",
    ):
        assert not _is_benign_empty_tail(_chain(text)), text


# ── gate: three conditions ────────────────────────────────────────


def test_swallows_when_requested_and_text_already_delivered():
    for text in (BENIGN_EXHAUSTED, BENIGN_BARE, BENIGN_EMPTY_OUTPUT):
        assert _swallow(text), text


def test_keeps_the_tail_when_no_voice_was_requested():
    assert not _swallow(BENIGN_EXHAUSTED, requested=False)


def test_keeps_the_tail_on_a_cold_turn_with_nothing_delivered():
    """No delivered body: the error text stays visible (user decision)."""
    for delivered in ("", None):
        assert not _swallow(BENIGN_EXHAUSTED, delivered=delivered), repr(delivered)


def test_keeps_a_real_failure_even_when_requested_and_delivered():
    for text in REAL_FAILURES:
        assert not _swallow(text), text


def test_keeps_a_body_plus_tail_even_when_requested_and_delivered():
    assert not _swallow(f"好的喵。{BENIGN_EXHAUSTED}")


def test_keeps_a_persona_custom_error_message():
    """A persona `custom_error_message` replaces the text with arbitrary wording.

    It never matches the family, so it stays visible — fail-open by design.
    """
    for text in (
        "人家现在有点累，等下再陪你说话好不好喵……",
        "API 额度用完了，主人去充点值吧喵。",
        "LLM 响应错误: All chat models failed: APIConnectionError: Connection error.",
    ):
        assert not _is_benign_empty_tail(_chain(text)), text
        assert not _swallow(text), text


# ── the delivered-text extra guard ────────────────────────────────


def test_delivered_text_extra_ignores_a_non_list_value():
    """Iterating a bare string would fake "body already delivered"."""
    event = MockEvent()
    event.set_extra("_tvls_pipeline_delivered", "body")
    assert _delivered_text_extra(event) == ""
    # ... so the gate must not fire on it.
    assert not _should_swallow_empty_tail(
        _chain(BENIGN_EXHAUSTED),
        voice_requested=True,
        delivered_text=_delivered_text_extra(event),
    )


def test_delivered_text_extra_joins_a_list():
    event = MockEvent()
    event.set_extra("_tvls_pipeline_delivered", ["主人晚上好喵~", "  ", "第二句"])
    assert _delivered_text_extra(event) == "主人晚上好喵~ 第二句"


def test_delivered_text_extra_is_empty_when_unset():
    event = MockEvent()
    assert _delivered_text_extra(event) == ""
    assert _delivered_text_extra(None) == ""


def test_delivered_text_extra_survives_a_raising_get_extra():
    """`context_utils._event_extra` swallows it; the gate must not open.

    The real `AstrMessageEvent.get_extra` is a plain dict lookup, so this is a
    defensive path — but if it ever raised and escaped, `call_handler` re-raises
    out of the decorate stage, so it is pinned rather than assumed.
    """

    class _Raising:
        def get_extra(self, key=None, default=None):
            raise RuntimeError("boom")

    assert _delivered_text_extra(_Raising()) == ""
    assert not _should_swallow_empty_tail(
        _chain(BENIGN_EXHAUSTED),
        voice_requested=True,
        delivered_text=_delivered_text_extra(_Raising()),
    )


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
    print(
        f"\nbenign-empty-tail filter: {total - failed}/{total} passed, {failed} failures"
    )
    raise SystemExit(1 if failed else 0)
