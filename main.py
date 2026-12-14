import asyncio
import importlib
import re

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import filter
from astrbot.api.provider import LLMResponse
from astrbot.api.star import Context, Star
from astrbot.core.message.components import Plain, Record
from astrbot.core.message.message_event_result import ResultContentType
from astrbot.core.platform.astr_message_event import AstrMessageEvent

from . import context_utils, text_utils, voice_utils
from .tools import VoiceTool
from .tools.voice_tool import build_description


def _load_chatui_special_default_prompt() -> str:
    """Read the WebChat special default persona from wherever it lives.

    AstrBot <= 4.29 keeps it in ``astrbot.core.astr_main_agent_resources``;
    4.30 deleted that module and moved the constant to
    ``astrbot.core.astr_agent_runtime.main_agent.persona`` (also wrapping it in
    ``<persona_instructions>``). Both locations are tried so the WebChat
    special-default persona keeps being injected after the upgrade.
    """
    for module_name in (
        "astrbot.core.astr_main_agent_resources",
        "astrbot.core.astr_agent_runtime.main_agent.persona",
    ):
        try:
            module = importlib.import_module(module_name)
        except Exception:  # noqa: BLE001 - the other layout simply lacks it
            continue
        value = getattr(module, "CHATUI_SPECIAL_DEFAULT_PERSONA_PROMPT", None)
        if isinstance(value, str) and value.strip():
            return value
    return ""


CHATUI_SPECIAL_DEFAULT_PERSONA_PROMPT = _load_chatui_special_default_prompt()

# Only a whole sentence repeated verbatim is collapsed: the boundary must be a
# sentence terminator, so laughter / stutters ("哈哈哈…", "好的好的") are never
# touched.
_SENTENCE_ENDINGS = "。？！?!~…"
_MIN_REPEAT_HALF = 8

# A restatement emitted after `tvls_send_voice` is sometimes a NEAR-copy of the
# reply rather than an exact one: measured 2026-12-09 14:06 (conversation 54),
# a single character changed (`撕` -> `抠`) inside an otherwise identical
# 60-character reply. That shape is neither a prefix nor a suffix of what the
# user already read, so both existing rules miss it and the sentence lands in
# the bubble twice.
#
# Edit distance is the separator similarity is not. Across the 27 measured
# segment pairs every restatement sits at 0 or 1 edits from the delivered text,
# and every genuinely different segment at 13 or more. A bound of 2 is therefore
# far inside the gap (11 edits of headroom) while still only ever dropping
# wording that adds no information — this is strictly narrower than the
# similarity-threshold approach v1.13.9 rejected, and that rejection stands for
# the paraphrase class, which this rule does not touch.
_MAX_NEAR_DUP_EDITS = 2
# Below this length one edit changes too much to judge safely, and the suffix
# rule above already covers the short restatements that occur ("喵~").
_MIN_NEAR_DUP_LEN = 8

# AstrBot treats an empty model completion as a hard failure
# (`EmptyModelOutputError`). In voice-tool mode the model is *instructed* to stay
# silent after `tvls_send_voice`, so such a completion is the protocol working as
# designed and the turn's text has already been delivered.
#
# The provider swallows the exception (`openai_source.py:696-703`) and the runner
# then ends the candidate list, so on the no-persona-error path the user sees the
# bare `All available chat models are unavailable.`, and on the escape path the
# wrapped `All chat models failed: EmptyModelOutputError: ...`. The v1.13.3 filter
# looked for `EmptyModelOutputError` / `no usable output` as substrings, which are
# NOT on that path: it fired 0 times in production.
#
# A persona-level `custom_error_message` replaces the whole text with arbitrary
# user-authored wording (`tool_loop_agent_runner.py:912-915`). Arbitrary wording
# cannot match the anchored family and keeps its error visible (fail-open). The
# one way through is an operator pasting a family text byte-for-byte as their
# persona fallback wording — accepted, since it is then literally the same string
# the family exists to drop.
#
# This filter is deliberately narrower than its predecessor on every axis:
#   * anchored `fullmatch` + all-`Plain` ⇒ a chain that also carries body text
#     (same `Plain` or a preceding one) can never match, so a reply is never
#     lost;
#   * only these two texts are on the family ⇒ every other
#     `All chat models failed: <ExcType>` is a REAL failure and stays visible.
# The all-`Plain` requirement also keeps media chains out of reach.
_FAMILY_TAIL_RE = re.compile(
    r"\s*(?:LLM 响应错误[:：]\s*)?(?:"
    r"All available chat models are unavailable\.?"
    r"|All chat models failed[:：]\s*EmptyModelOutputError\b.*"
    r"|(?:OpenAI )?completion has no usable output\b.*"
    r")\s*",
    re.DOTALL | re.IGNORECASE,
)


def _chain_plain_text(chain) -> str:
    """Plain text of a MessageChain, or of a raw component list (best effort)."""
    getter = getattr(chain, "get_plain_text", None)
    if callable(getter):
        try:
            return getter() or ""
        except Exception:
            return ""
    parts: list[str] = []
    for comp in chain or []:
        text = getattr(comp, "text", None)
        if isinstance(text, str):
            parts.append(text)
    return "".join(parts)


def _chain_components(chain) -> list:
    """Components of a MessageChain, or of a raw component list."""
    comps = getattr(chain, "chain", chain)
    try:
        return list(comps or [])
    except TypeError:
        return []


_ERROR_TEXT_RE = re.compile(
    r"(?:LLM\s*响应错误|Error occurred during AI execution|"
    r"All chat models failed|All available chat models are unavailable|"
    r"No messages remain for the LLM request|"
    r"completion has no usable output)",
    re.IGNORECASE,
)


def _looks_like_error_text(text: str) -> bool:
    """True when `text` is (or contains) a framework error message.

    The voice must never read an error aloud: the user should read a failure,
    not hear it in the character's voice. `_FAMILY_TAIL_RE` covers only the two
    BENIGN empty-output texts; this guard is broader on purpose, because the
    voice source is built from whatever the stream delivered, and a real failure
    (e.g. `APITimeoutError`) is delivered too.
    """
    return bool(_ERROR_TEXT_RE.search(text or ""))


def _is_benign_empty_tail(chain) -> bool:
    """True only when the WHOLE chain is exactly a "the model stayed silent" tail.

    Matching requires every component to be `Plain` and the concatenation of
    their texts to be family-exact, so any body text — whether in the same
    `Plain` or a preceding one — makes the chain unmatchable. That is what makes
    "never delete a user's reply" a property of the shape rather than of a guard.
    """
    comps = _chain_components(chain)
    if not comps:
        return False
    if not all(isinstance(comp, Plain) for comp in comps):
        return False
    text = "".join((getattr(comp, "text", None) or "") for comp in comps)
    return bool(_FAMILY_TAIL_RE.fullmatch(text))


def _delivered_text_extra(event) -> str:
    """The turn's already-shipped body text, joined, from `_tvls_pipeline_delivered`.

    The extra is a list of segments written by `_record_delivered_text`. A list
    guard mirrors `delivered_voice_text()`: iterating a bare string here would
    join it character by character and make the "body already delivered" gate
    fire on text the user never saw. The read goes through
    `context_utils._event_extra` so a raising `get_extra` degrades to "nothing
    delivered" instead of escaping the decorate stage.
    """
    recorded = context_utils._event_extra(event, "_tvls_pipeline_delivered", None) or []
    if not isinstance(recorded, list):
        return ""
    return " ".join(str(t).strip() for t in recorded if str(t).strip())


def _should_swallow_empty_tail(chain, *, voice_requested: bool, delivered_text) -> bool:
    """Decide whether to drop `chain`, the single gate both call sites share.

    Three conditions must hold together; anything else is left untouched:

    1. the whole chain is a benign tail (see `_is_benign_empty_tail`);
    2. the model asked for a voice this turn;
    3. the turn already delivered body text, so the user is not left with only
       an error message. On a cold turn the text stays visible: a silent turn is
       the real failure and the operator must see it.
    """
    if not voice_requested:
        return False
    if not str(delivered_text or "").strip():
        return False
    return _is_benign_empty_tail(chain)


def _is_redundant_tail(piece: str, pending: str, delivered: str) -> bool:
    """Is this chunk pure repetition of text the user has already read?

    The only shape accepted here is one that cannot lose information: the
    candidate (`pending + piece`) must be a SUFFIX of `delivered`, i.e. it adds
    zero new characters and merely re-states the end of the reply the user
    already received.

    Real case this exists for (2026-12-05 14:26): the model wrote its reply in
    the tool-calling step, the following ordered-silence step produced an empty
    completion, the framework retried against a fallback provider, and that
    provider emitted only `"喵~"` — a suffix of the reply already shown.

    Deliberately does NOT try to catch paraphrases. The 6 real duplicates
    measured on 2026-12-03 diverge from the original at character 1..18 and are
    not suffixes; separating those from a legitimate follow-up is impossible
    here because the similarity ranges overlap (lowest real duplicate 0.382 vs
    most similar legitimate pair 0.411). Guessing there would delete text the
    user may have needed.

    A NEAR-copy (one or two characters changed, the 2026-12-09 14:06 shape) is
    not a paraphrase and is handled by `_is_near_duplicate` instead, which uses
    edit distance: that gap is 1 vs 13 across the measured pairs, so the same
    objection does not apply.
    """
    candidate = f"{pending}{piece}".strip()
    base = delivered.strip()
    if not candidate or not base:
        return False
    if len(candidate) > len(base):
        return False
    return base.endswith(candidate)


def _bounded_edit_distance(a: str, b: str, limit: int) -> int:
    """Levenshtein distance of `a` and `b`, abandoned as `limit + 1`.

    Bounded by the caller's `limit` so a long legitimate segment cannot cost a
    full `O(len(a) * len(b))` matrix: the up-front length check rejects the
    obvious misses, and a row whose best cell is already more than `limit` below
    the remaining rows can never recover (`|D[i+1][j] - D[i][j]| <= 1`), so the
    scan stops there and reports "too far".
    """
    if a == b:
        return 0
    if not a or not b:
        return limit + 1
    if abs(len(a) - len(b)) > limit:
        return limit + 1
    previous = list(range(len(b) + 1))
    rows = len(a)
    for i, char_a in enumerate(a, 1):
        current = [i] + [0] * len(b)
        best = i
        for j, char_b in enumerate(b, 1):
            current[j] = min(
                previous[j] + 1,
                current[j - 1] + 1,
                previous[j - 1] + (char_a != char_b),
            )
            if current[j] < best:
                best = current[j]
        if best - (rows - i) > limit:
            return limit + 1
        previous = current
    return previous[-1]


def _is_near_duplicate(piece: str, pending: str, delivered: str) -> bool:
    """Is `pending + piece` the delivered reply re-stated with a character or two changed?

    Real case this exists for (2026-12-09 14:06): the model wrote a 60-character
    reply in the step that called `tvls_send_voice`, then restated it after the
    tool result with ONE character swapped (`去撕它` -> `去抠它`). The restatement
    is neither a prefix nor a suffix of what the user already read, so
    `_is_redundant_tail` and the prefix rule both pass it through and the user
    gets the same sentence twice in one bubble.

    `_is_redundant_tail` documents why SIMILARITY cannot separate a restatement
    from a legitimate follow-up (lowest real duplicate 0.382 vs most similar
    legitimate pair 0.411). Edit distance can: across the 27 measured pairs, all
    of them from conversation 54, every restatement is 0 or 1 edits away from the
    delivered text while every genuinely different segment is 13+ edits away.
    Dropping at `<= _MAX_NEAR_DUP_EDITS` therefore only ever removes wording that
    carries no new information, and deliberately leaves the paraphrase class
    exactly as it is today.
    """
    candidate = f"{pending}{piece}".strip()
    base = delivered.strip()
    if len(candidate) < _MIN_NEAR_DUP_LEN or not base:
        return False
    if abs(len(candidate) - len(base)) > _MAX_NEAR_DUP_EDITS:
        return False
    return (
        _bounded_edit_distance(candidate, base, _MAX_NEAR_DUP_EDITS)
        <= _MAX_NEAR_DUP_EDITS
    )


def _collapse_verbatim_repeat(text: str) -> str:
    """Turn `X + X` into `X` when X is one sentence repeated verbatim.

    Defensive on every axis: exact halves only, at least
    `_MIN_REPEAT_HALF` characters each, and the last character before the seam
    must end a sentence. Anything else is returned unchanged.
    """
    for _ in range(3):
        size = len(text)
        if size < _MIN_REPEAT_HALF * 2 or size % 2:
            break
        half = size // 2
        head, tail = text[:half], text[half:]
        if head != tail or head[-1] not in _SENTENCE_ENDINGS:
            break
        text = head
    return text


class TextVoiceLangSplit(Star):
    """Translate LLM text before TTS so display and speech use different languages.

    Voice tool mode (`enable_llm_voice_tool`) has exactly one voice owner: the
    turn-end service, which runs after the turn's last message has actually
    been delivered. The tool itself only records a request — it runs before
    the reply exists, so it cannot decide the length question (see
    `voice_utils.voice_gate_text`).
    """

    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self._streaming_texts: dict[str, str] = {}
        self._filter_patterns: list = []
        self._voice_tool: VoiceTool | None = None
        self._filter_patterns = text_utils.compile_filter_patterns(
            config.get("remove_patterns", [])
        )
        concurrency = int(config.get("tts_concurrency", 2))
        self._tts_semaphore = (
            asyncio.Semaphore(concurrency) if concurrency > 0 else None
        )
        self._bg_tasks: set[asyncio.Task] = set()
        self._terminated: bool = False
        self._persona_api_warned: bool = False
        self._temp_manager = voice_utils.TempFileManager()

    async def initialize(self):
        logger.info("[text_voice_lang_split] Plugin initialized")

        if self._voice_tool is None:
            self._voice_tool = VoiceTool(plugin=self)
        self._voice_tool.active = self.config.get("enable_llm_voice_tool", False)
        max_chars = voice_utils.coerce_max_chars(self.config.get("tts_max_chars", 0))
        # The description is read when AstrBot builds the request, so assigning
        # it here keeps the model's guidance in sync with the live config.
        self._voice_tool.description = build_description(max_chars)
        self.context.add_llm_tools(self._voice_tool)
        if self._voice_tool.active:
            logger.info(
                "[text_voice_lang_split] Voice tool enabled; voice follows the "
                f"turn's delivered text (max_chars={max_chars or 'unlimited'})"
            )
            self._log_message_count_settings()

    def _log_message_count_settings(self) -> None:
        """Log the core knobs that decide how many messages a turn ships.

        One line per boot: whether the whole turn is merged into one message
        depends on these three values together, and the combination is not
        visible anywhere else in the log (this is also the fastest way to tell
        "the merge silently did not happen" from "the merge happened").
        """
        try:
            settings = self.context.get_config().get("provider_settings", {})
        except Exception:
            logger.debug(
                "[text_voice_lang_split] Could not read provider_settings for the "
                "message-count log line",
                exc_info=True,
            )
            return
        logger.info(
            "[text_voice_lang_split] Message count: "
            f"buffer_intermediate_messages={settings.get('buffer_intermediate_messages')}, "
            f"streaming_response={settings.get('streaming_response')}, "
            f"unsupported_streaming_strategy={settings.get('unsupported_streaming_strategy')!r} "
            "(merge needs buffer=true + streaming=false + strategy!='turn_off')"
        )

    # ── turn state ────────────────────────────────────────────────────

    def _get_session_key(self, event: AstrMessageEvent) -> str:
        return event.unified_msg_origin

    def _reset_turn_state(self, event: AstrMessageEvent) -> None:
        """Clear per-turn voice state; warn if the previous turn left a request.

        `on_llm_request` fires once per turn, so this is the only safe place to
        forget state: a follow-up turn can reuse the same event object.
        """
        if event.get_extra("_tvls_voice_requested", False) and not event.get_extra(
            "_tvls_deferred_voice_sent", False
        ):
            logger.warning(
                "[text_voice_lang_split] A voice requested in the previous turn "
                "was never delivered (the final message was not sent)"
            )
        # A prefetch still pending here was never consumed (its turn did not
        # reach the stream-end consumer); cancel it so the audio cannot leak.
        voice_utils.discard_voice_prefetch(
            event.get_extra(voice_utils.VOICE_PREFETCH_KEY, None)
        )
        for key in (
            "_tvls_decorated",
            "_tvls_pipeline_delivered",
            "_tvls_final_seen",
            "_tvls_voice_requested",
            "_tvls_deferred_voice_sent",
            "_tvls_text_seen",
            "_tvls_stream_text",
            voice_utils.VOICE_PREFETCH_KEY,
        ):
            event.set_extra(key, None)

    def _record_delivered_text(self, event: AstrMessageEvent) -> None:
        """Accumulate the text of the message that was just shipped.

        Called from `after_message_sent`, where `event.get_result()` is still
        the chain RespondStage delivered (it is cleared right after the hook),
        so sibling plugins' rewrites are already applied. A per-result marker
        makes a duplicated hook firing harmless without relying on `id()`.
        """
        result = event.get_result()
        if result is None or getattr(result, "_tvls_confirmed", False):
            return
        try:
            plain = [
                comp.text
                for comp in result.chain
                if isinstance(comp, Plain) and comp.text and comp.text.strip()
            ]
        except Exception:
            plain = []
        if plain:
            recorded = list(event.get_extra("_tvls_pipeline_delivered", None) or [])
            recorded.append(" ".join(text.strip() for text in plain))
            event.set_extra("_tvls_pipeline_delivered", recorded)
        try:
            result._tvls_confirmed = True
        except Exception:  # pragma: no cover - exotic result object
            logger.debug(
                "[text_voice_lang_split] Could not mark the result as recorded"
            )

    def delivered_voice_text(self, event: AstrMessageEvent) -> str:
        """The text a voice for this turn would speak, from ONE authority.

        Preference order matters: the decorated, shipped chain is what the user
        read in the conversation. `send_message_to_user` text is used only when
        the turn shipped no decorated text at all — concatenating the two would
        voice content the user never received as a single message.
        """
        recorded = event.get_extra("_tvls_pipeline_delivered", None) or []
        if isinstance(recorded, list) and recorded:
            return " ".join(str(t).strip() for t in recorded if str(t).strip())
        sent = (
            event.get_extra("_send_message_to_user_current_session_plain_texts", None)
            or []
        )
        if not isinstance(sent, list):
            return ""
        return " ".join(str(t).strip() for t in sent if str(t).strip()).strip()

    def voice_gate_for_text(self, text: str) -> voice_utils.VoiceGate:
        """Gate helper shared by the tool and the turn-end service."""
        return voice_utils.voice_gate_text(text, self.config, self._filter_patterns)

    def start_voice_prefetch(self, event: AstrMessageEvent) -> None:
        """Warm the voice as soon as the reply text exists (tool-call time).

        The newest AstrBot runs a turn as ONE `send_streaming` call and executes
        the voice tool while that stream is still being consumed, so for the
        measured write-first turns (`reply_written_before_tool=True`, the common
        shape) the complete reply has already reached the user at this moment.
        Translating and synthesising now overlaps the model's post-tool step,
        which is otherwise pure waiting: the gap between the text bubble and the
        voice drops from translate+TTS (8-15 s measured) to the send itself.

        Only a PREFETCH: `send_streaming_follow_up` still owns delivery and
        still speaks the FINAL delivered text. The audio is reused only when
        that text is identical to the snapshot translated here, so a reply the
        model extends or restates after the tool call is never voiced from stale
        text — it is rebuilt from what the user actually read.
        """
        if self._terminated:
            return
        if not self.config.get("prefetch_voice_during_stream", True):
            return
        if not getattr(event, "_tvls_stream_patched", False):
            # `send_streaming_follow_up` is the only consumer: without the
            # wrapper the audio would never be sent, nor cleaned up.
            return
        if event.get_extra("_tvls_deferred_voice_sent", False):
            return
        if event.get_extra(voice_utils.VOICE_PREFETCH_KEY, None) is not None:
            return
        text = str(event.get_extra("_tvls_stream_text", "") or "").strip()
        if not text:
            # Call-first turn: nothing has been delivered yet, so there is no
            # text to translate. Delivery waits for the stream to finish.
            logger.debug(
                "[text_voice_lang_split] Voice prefetch skipped: no text was "
                "delivered before the tool call (call-first turn)"
            )
            return
        gate = self.voice_gate_for_text(text)
        if not gate.ok:
            # The follow-up logs the refusal with both numbers; translating a
            # turn that cannot be voiced would only burn tokens.
            return
        tts_provider = self.context.get_using_tts_provider(event.unified_msg_origin)
        if not tts_provider:
            return
        event.set_extra(
            voice_utils.VOICE_PREFETCH_KEY,
            voice_utils.start_voice_prefetch(
                self.context,
                self.config,
                event,
                gate,
                tts_provider,
                self._tts_semaphore,
            ),
        )
        logger.info(
            "[text_voice_lang_split] Voice prefetch started at tool-call time "
            f"({len(gate.text)} chars): translate+TTS now overlap the rest of "
            "the stream"
        )

    async def _suppress_duplicate_tool_text(
        self, event: AstrMessageEvent, result
    ) -> bool:
        """Drop an exact repeat of the delivered reply after the tool call.

        AstrBot delivers every tool-loop step separately, so a model that
        repeats its reply after the tool result posts the same text twice and
        the turn-end voice reads it twice. Only a plain-text chain identical to
        the last delivered text is removed, and only when the voice can
        actually be produced from the already delivered text; media, different
        text and turns without a voice request keep their current behavior.
        """
        chain = result.chain
        if not chain or not all(isinstance(comp, Plain) for comp in chain):
            return False
        current = " ".join(
            comp.text.strip() for comp in chain if comp.text and comp.text.strip()
        )
        delivered = event.get_extra("_tvls_pipeline_delivered", None) or []
        if not current or not isinstance(delivered, list) or not delivered:
            return False
        last = str(delivered[-1]).strip()
        if not last or current != last:
            return False
        env = await voice_utils.voice_gate_env(self.context, self.config, event)
        gate = self.voice_gate_for_text(self.delivered_voice_text(event))
        if not (env.ok and gate.ok):
            logger.info(
                "[text_voice_lang_split] Duplicate post-tool text left in place: "
                f"voice unavailable ({env.reason or gate.reason})"
            )
            return False
        chain.clear()
        result.result_content_type = ResultContentType.GENERAL_RESULT
        result.use_t2i_ = False
        self._streaming_texts.pop(self._get_session_key(event), None)
        await self._maybe_send_turn_voice(event)
        logger.info(
            "[text_voice_lang_split] Suppressed the identical post-tool text "
            "message; the voice is serviced from the delivered text"
        )
        return True

    async def _collapse_duplicate_reply_text(
        self, event: AstrMessageEvent, result
    ) -> bool:
        """Collapse a reply the model emitted twice inside one merged turn.

        The model re-emits its sentence after `tvls_send_voice` returns (this is
        the same behaviour v1.13.1 suppressed across two messages). With
        `buffer_intermediate_messages` both copies ship in ONE message, and a
        sibling decorating plugin that runs before this one
        (`meme_manager`, priority 99999) normalizes adjacent plain segments into
        a single one — so both shapes must be handled:
        adjacent identical segments, and one segment whose text is exactly the
        same sentence twice.

        Same policy as the message-level suppression: tool mode + a live voice
        request, exact text only, and only when the voice can actually be
        produced from what is left — otherwise the duplicate is left alone.
        Never touches media, never reorders, never rewrites remaining text.
        """
        chain = result.chain
        kept: list = []
        planned: list[tuple[object, str]] = []
        dropped = 0
        previous = None
        for comp in chain:
            if isinstance(comp, Plain):
                text = (comp.text or "").strip()
                if text and text == previous:
                    dropped += 1
                    continue
                collapsed = _collapse_verbatim_repeat(text)
                if collapsed != text:
                    planned.append((comp, collapsed))
                previous = collapsed
            else:
                # Strictly adjacent only: any other segment breaks the run.
                previous = None
            kept.append(comp)
        if not dropped and not planned:
            return False

        replaced = {id(comp): collapsed for comp, collapsed in planned}
        candidate = " ".join(
            replaced.get(id(comp), (comp.text or "").strip())
            for comp in kept
            if isinstance(comp, Plain)
            and replaced.get(id(comp), (comp.text or "").strip())
        )
        env = await voice_utils.voice_gate_env(self.context, self.config, event)
        gate = self.voice_gate_for_text(candidate)
        if not (env.ok and gate.ok):
            logger.info(
                "[text_voice_lang_split] Duplicate reply text left in place: "
                f"voice unavailable ({env.reason or gate.reason})"
            )
            return False

        for comp, collapsed in planned:
            comp.text = collapsed
        chain[:] = kept
        logger.info(
            "[text_voice_lang_split] Collapsed duplicate reply text inside the "
            f"merged turn ({dropped} repeated segment(s), "
            f"{len(planned)} verbatim repeat(s))"
        )
        return True

    # ── pipeline hooks ────────────────────────────────────────────────

    @filter.on_decorating_result(priority=999)
    async def on_decorating_result(self, event: AstrMessageEvent):
        result = event.get_result()
        if not result or not result.chain:
            return

        if _should_swallow_empty_tail(
            result.chain,
            voice_requested=bool(event.get_extra("_tvls_voice_requested", False)),
            delivered_text=_delivered_text_extra(event),
        ):
            logger.warning(
                "[text_voice_lang_split] Dropped AstrBot's benign 'empty model "
                "output' tail (voice requested, body already delivered) "
                f"umo={event.unified_msg_origin} delivered_chars="
                f"{len(self.delivered_voice_text(event))} dropped="
                f"{_chain_plain_text(result.chain)[:200]!r}"
            )
            event.clear_result()
            return

        if not result.is_llm_result():
            return

        if not await voice_utils.is_tvls_enabled(event):
            logger.debug("[text_voice_lang_split] Voice disabled for session, skip")
            return

        if event.get_extra("action_type") == "live":
            return

        tool_mode = bool(self.config.get("enable_llm_voice_tool", False))

        # AstrBot ships every tool-loop step as its own message. A model that
        # repeats the reply after the tool result would post the same text
        # twice (and the turn-end voice would read it twice). Suppress exactly
        # that duplicate: only an all-plain chain identical to the already
        # delivered text, only in tool mode with a voice request, and only when
        # the voice can actually be produced. Media and different text stay.
        if (
            tool_mode
            and event.get_extra("_tvls_decorated", False)
            and event.get_extra("_tvls_final_seen", False)
            and event.get_extra("_tvls_voice_requested", False)
            and await self._suppress_duplicate_tool_text(event, result)
        ):
            return

        # With `buffer_intermediate_messages` the whole tool-loop turn ships as
        # ONE chain, so a model that repeats its sentence across steps lands the
        # same text twice inside the same message — the cross-message
        # suppression below can never see that. Collapse exactly the adjacent
        # identical plain segments (tool mode + requested voice only).
        if tool_mode and event.get_extra("_tvls_voice_requested", False):
            logger.info(
                "[text_voice_lang_split] Reply chain at priority 999: "
                + " | ".join(
                    f"{type(comp).__name__}:{len(getattr(comp, 'text', '') or '')}"
                    for comp in result.chain
                )
            )
            await self._collapse_duplicate_reply_text(event, result)

        # The tool-loop delivers the assistant text of every step separately.
        # Only the first one carries the reply; later ones are handled by the
        # turn-end service. Neither may keep the built-in TTS enabled.
        if event.get_extra("_tvls_decorated", False):
            result.result_content_type = ResultContentType.GENERAL_RESULT
            result.use_t2i_ = False
            self._streaming_texts.pop(self._get_session_key(event), None)
            return

        tts_provider = self.context.get_using_tts_provider(event.unified_msg_origin)
        if not tts_provider:
            logger.debug("[text_voice_lang_split] No TTS provider configured, skip")
            return

        if not await voice_utils.session_tts_enabled(event):
            logger.debug("[text_voice_lang_split] TTS disabled for session, skip")
            return

        provider_config = self.context.get_config(event.unified_msg_origin)
        if not provider_config.get("provider_tts_settings", {}).get("enable", False):
            logger.debug("[text_voice_lang_split] TTS globally disabled, skip")
            return

        plain_texts: list[tuple[int, Plain]] = []
        for i, comp in enumerate(result.chain):
            if isinstance(comp, Plain) and comp.text.strip():
                plain_texts.append((i, comp))

        if not plain_texts:
            return

        event.set_extra("_tvls_decorated", True)

        full_text = "".join(comp.text for _, comp in plain_texts)
        if len(full_text.strip()) < 2:
            result.result_content_type = ResultContentType.GENERAL_RESULT
            result.use_t2i_ = False
            return

        gate = voice_utils.voice_gate_text(
            full_text, self.config, self._filter_patterns
        )
        if not gate.ok:
            logger.info(
                "[text_voice_lang_split] No voice for this message "
                f"({gate.reason}: {gate.length}/{gate.max_chars} chars)"
            )
            result.result_content_type = ResultContentType.GENERAL_RESULT
            result.use_t2i_ = False
            self._streaming_texts.pop(self._get_session_key(event), None)
            return

        if tool_mode:
            # GENERAL_RESULT blocks the built-in TTS, so the plugin stays the
            # only source of audio for this message.
            result.result_content_type = ResultContentType.GENERAL_RESULT
            result.use_t2i_ = False
            self._streaming_texts.pop(self._get_session_key(event), None)
            if event.get_extra("_tvls_voice_requested", False) and event.get_extra(
                "_tvls_final_seen", False
            ):
                # The turn's last message and the voice it asks for: wait for
                # the audio, then attach it so ONE message carries both.
                if await self._ship_turn_with_voice(event, result, gate.text):
                    return
            logger.debug(
                "[text_voice_lang_split] Voice tool mode: delivering text only; "
                "the turn-end service may still voice it"
            )
            return

        logger.info(f"[text_voice_lang_split] Translating: '{full_text[:50]}...'")

        voice = await voice_utils.produce_voice_paths(
            self.context,
            self.config,
            event,
            gate.text,
            tts_provider,
            self._tts_semaphore,
        )
        if voice is None:
            self._streaming_texts.pop(self._get_session_key(event), None)
            result.result_content_type = ResultContentType.GENERAL_RESULT
            result.use_t2i_ = False
            logger.info("[text_voice_lang_split] Translation failed, text only")
            return

        for path, _ in voice:
            event.track_temporary_local_file(path)
        for path, chunk_text in voice:
            result.chain.append(Record(file=path, url=path, text=chunk_text))
        result.result_content_type = ResultContentType.GENERAL_RESULT
        result.use_t2i_ = False
        self._streaming_texts.pop(self._get_session_key(event), None)

        logger.info("[text_voice_lang_split] Voice appended to result chain")

    @filter.on_waiting_llm_request()
    async def on_waiting_llm_request(self, event: AstrMessageEvent):
        """Install the streaming wrapper before the reply starts streaming.

        AstrBot 4.30 dispatches `OnLLMRequestEvent` from the background turn task
        (`astrbot/core/agent/runtime.py:445` -> `main_agent/builder.py:234-243`),
        so `on_llm_request` can run AFTER `RespondStage` already resolved and
        invoked `event.send_streaming` (`respond/stage.py:301`). The log shows
        exactly that on 2026-12-03: `Prepare to send` at 23:33:08, this plugin's
        `on_llm_request` at 23:33:11, tool call at 23:33:20 — all one event.

        Rebinding an attribute cannot wrap a coroutine that is already running,
        so the wrapper never ran and the turn was silent. This hook is dispatched
        at `astrbot/core/agent_input.py:433` inside `prepare_agent_input`, called
        from `internal.py:133` — strictly before `set_result`/`yield` at
        `internal.py:192-198`, hence strictly before the platform call.

        Returns None and never stops the event on purpose: `call_event_hook`
        discards handler return values and reports "stopped" as
        `event.is_stopped()` (`context_utils.py:189`), and `agent_input.py:433`
        treats a truthy result as "reject this input". So the hazard is
        `stop_event()`, not the return value — and a handler that stopped the
        event here would silently drop the user's message.
        """
        self._ensure_stream_patch(event)
        return None

    @filter.on_llm_request()
    async def on_llm_request(self, event: AstrMessageEvent, req):
        self._reset_turn_state(event)
        # Capture before the streaming-patch guard: the guard returns early on
        # later calls, and the snapshot must exist for every voice path.
        await self._capture_translation_context(event, req)
        # Additive, not a replacement: runtimes that only dispatch
        # OnLLMRequestEvent (dify/coze/dashscope/deerflow, `third_party.py:353`)
        # never see the waiting hook but still stream through RespondStage.
        self._ensure_stream_patch(event)

    def _ensure_stream_patch(self, event: AstrMessageEvent) -> None:
        """Wrap `event.send_streaming` exactly once per turn.

        Idempotent because one event can reach `prepare_agent_input` twice
        (`process_stage/stage.py:118-120` continues into the same sub-stage that
        runs it again at `:154-156`); a second wrap would voice and deliver the
        turn twice.

        The per-call `delivered` list below lives inside `_patched`, not on the
        event, so reusing an event object across turns is safe.
        """
        if getattr(event, "_tvls_stream_patched", False):
            return
        original = event.send_streaming
        logger.info(
            "[text_voice_lang_split] Streaming wrapper installed (send_streaming "
            f"is now wrapped; umo={event.unified_msg_origin})"
        )

        async def _patched(stream, *args, **kwargs):
            stream_ok = False
            delivered: list[str] = []
            swallowed = False
            dropped_repeat = False

            def _remember(piece_text: str) -> None:
                """Append forwarded text and publish it for the voice tool.

                The tool runs while this generator is still being consumed, so
                `_tvls_stream_text` is the only way it can see the reply that
                already reached the user — that snapshot is exactly what the
                voice prefetch translates. Setting `_tvls_text_seen` here too
                keeps the "reply was written BEFORE the tool call" signal and
                the text it describes from ever disagreeing.

                Measured on conversation 54, that ordering is the duplicate
                condition: 6/6 recall and 0/42 false positives (write-first
                text-before-tool 6/6 duplicated; text-after-tool 0/35;
                call-first 0/7). It is also the ONLY reliable signal here —
                `show_tool_use_status=false` means `agent_output.py:296` never
                yields a `break` and `:302` never sends a `tool_call` chain,
                and `MessageCompleted` yields an empty chain on streaming turns
                (`agent_output.py:273-279`).
                """
                if not piece_text.strip():
                    return
                delivered.append(piece_text)
                event.set_extra("_tvls_stream_text", "".join(delivered))
                event.set_extra("_tvls_text_seen", True)

            # One line per streamed turn: proves in astrbot.log that the wrapper
            # actually ran. Installation alone is not evidence — on 4.30 the old
            # install point was reached too late for the platform call, and only
            # this line can tell "installed" apart from "invoked".
            #
            # Deliberately does NOT log the voice flag here: at entry the model
            # has not called `tvls_send_voice` yet, so it is always False on a
            # real voiced turn. The final flag is logged after the stream, where
            # it is meaningful.
            logger.info(
                "[text_voice_lang_split] Streaming wrapper running "
                f"(umo={event.unified_msg_origin})"
            )

            async def _filtered(inner):
                """Filter what the platform receives during a streamed turn.

                Streaming results bypass ResultDecorateStage entirely, so this
                wrapper is the only seam where a plugin can still change what
                the platform receives. Two things are dropped here:

                1. AstrBot's benign "empty model output" error chain — in voice
                   tool mode the model is *told* to stay silent after the tool,
                   so that empty completion is the protocol working as
                   designed, not a failure.
                2. The reply the model re-emits after the tool call. The same
                   suppression exists for non-streaming turns in
                   `_suppress_duplicate_tool_text`, but decoration never runs
                   for streaming. Repeat chunks stay held only while they still
                   match a prefix of the text the user already read, so genuine
                   new text flows straight through.
                """
                nonlocal swallowed, dropped_repeat
                # Held chains stay in their original form: replaying the real
                # chains (not a rebuilt MessageChain) keeps the adapter's
                # per-chain handling intact.
                held: list[tuple[object, str]] = []

                async for chain in inner:
                    if _should_swallow_empty_tail(
                        chain,
                        voice_requested=bool(
                            event.get_extra("_tvls_voice_requested", False)
                        ),
                        delivered_text="".join(delivered),
                    ):
                        swallowed = True
                        logger.warning(
                            "[text_voice_lang_split] Dropped AstrBot's benign "
                            "'empty model output' tail (voice requested, body "
                            "already delivered) "
                            f"umo={event.unified_msg_origin} "
                            f"delivered_chars={len(''.join(delivered).strip())} "
                            f"dropped={_chain_plain_text(chain)[:200]!r}"
                        )
                        continue

                    if getattr(chain, "type", "") in {
                        "break",
                        "reasoning",
                        "audio_chunk",
                        "tool_call",
                        "agent_stats",
                    }:
                        yield chain
                        continue

                    piece = _chain_plain_text(chain)
                    already = "".join(delivered).strip()
                    pending = "".join(held_piece for _, held_piece in held)
                    looks_like_repeat = (
                        bool(piece.strip())
                        and bool(already)
                        and bool(event.get_extra("_tvls_voice_requested", False))
                        and (
                            # (a) still replaying the same prefix: keep holding.
                            already.startswith((pending + piece).strip())
                            # (b) the tail of what was already delivered, verbatim.
                            #     This is the 2026-12-05 14:26 shape: the
                            #     ordered-silence/fallback step re-emitted "喵~",
                            #     which is a suffix of the reply the user already
                            #     read. A suffix introduces no new characters, so
                            #     dropping it cannot lose information.
                            #
                            #     Deliberately narrow: paraphrases are NOT
                            #     covered (the 6 measured 12-03 duplicates share
                            #     only 4,4,1,18,3,5 leading chars and no suffix),
                            #     because separating them from a legitimate
                            #     follow-up is impossible at this layer —
                            #     similarity ranges overlap (lowest real
                            #     duplicate 0.382 vs most similar legitimate
                            #     pair 0.411).
                            or _is_redundant_tail(piece, pending, already)
                            # (c) the same reply re-stated with a character or
                            #     two changed (the 2026-12-09 14:06 shape: `撕`
                            #     -> `抠`). Not a prefix and not a suffix, so (a)
                            #     and (b) both miss it. It adds no information,
                            #     and the measured edit-distance gap is 1 vs 13.
                            or _is_near_duplicate(piece, pending, already)
                        )
                    )
                    if looks_like_repeat:
                        held.append((chain, piece))
                        continue

                    while held:
                        held_chain, held_piece = held.pop(0)
                        _remember(held_piece)
                        yield held_chain

                    _remember(piece)
                    yield chain

                if held:
                    repeat_text = "".join(held_piece for _, held_piece in held)
                    base = "".join(delivered).strip()
                    if repeat_text.strip() == base:
                        dropped_repeat = True
                        logger.info(
                            "[text_voice_lang_split] Dropped the reply the model "
                            "re-emitted after the voice tool; the user already read it"
                        )
                    elif _is_redundant_tail(repeat_text, "", base):
                        # The held text is the TAIL of what the user already read
                        # (the 2026-12-05 14:26 "喵~" shape). It adds no new
                        # characters, so dropping it cannot lose information.
                        dropped_repeat = True
                        logger.info(
                            "[text_voice_lang_split] Dropped a redundant tail the "
                            "model re-emitted after the voice tool "
                            f"({len(repeat_text.strip())} chars, already the end "
                            "of the delivered reply); the user already read it"
                        )
                    elif _is_near_duplicate(repeat_text, "", base):
                        # The held text is the reply the user already read, with a
                        # character or two changed (the 2026-12-09 14:06 `撕` ->
                        # `抠` shape). Measured edit distance is 1, against 13+
                        # for every genuinely different segment, so dropping it
                        # cannot lose information.
                        dropped_repeat = True
                        logger.info(
                            "[text_voice_lang_split] Dropped a near-identical "
                            "restatement the model emitted after the voice tool "
                            f"({len(repeat_text.strip())} vs {len(base)} chars, "
                            f"at most {_MAX_NEAR_DUP_EDITS} characters different); "
                            "the user already read it"
                        )
                    else:
                        while held:
                            held_chain, held_piece = held.pop(0)
                            if held_piece.strip():
                                delivered.append(held_piece)
                            yield held_chain

            try:
                await original(_filtered(stream), *args, **kwargs)
                stream_ok = True
            finally:
                # Observed AFTER the stream, where it is meaningful: the tool may
                # have recorded the request while the stream was running, so this
                # is the value the follow-up below will actually decide on.
                logger.info(
                    "[text_voice_lang_split] Streaming wrapper finished "
                    f"(stream_ok={stream_ok}, "
                    f"voice_requested="
                    f"{bool(event.get_extra('_tvls_voice_requested', False))}, "
                    f"delivered_chars={len(''.join(delivered).strip())}, "
                    f"umo={event.unified_msg_origin})"
                )
                # The wrapper is the authority for what the user actually
                # received, so its accumulated text must WIN over whatever
                # `on_llm_response` seeded — not only when a chunk was dropped.
                #
                # Real failure this fixes (2026-12-05 14:26): the model wrote a
                # 36-char reply in the tool step, then the ordered-silence step
                # produced an empty completion, the framework switched to a
                # fallback provider, and that fallback emitted only "喵~". So
                # `on_llm_response` fired with a 1-effective-char text, the
                # wrapper delivered 38 chars, and because neither `swallowed`
                # nor `dropped_repeat` was set the seed survived. The voice gate
                # then saw "empty: 1/98 chars" and dropped the voice for a turn
                # whose text was fully delivered.
                #
                # A SHORTER seed is exactly how that happens, so prefer the
                # wrapper's text whenever it forwarded anything. When it
                # forwarded nothing (the whole segment was held and dropped),
                # keep the existing seed instead of popping it — a pop would
                # turn "the duplicate was suppressed" into "the turn went
                # silent", which is worse than the duplicate.
                forwarded = "".join(delivered).strip()
                seeded = str(
                    self._streaming_texts.get(event.unified_msg_origin) or ""
                ).strip()
                # Never voice an error. `forwarded` is whatever the stream
                # delivered, and a real failure (`APITimeoutError` etc.) is
                # delivered too — reading it aloud in the character's voice is
                # wrong, and the user can already read it.
                if forwarded and _looks_like_error_text(forwarded):
                    logger.info(
                        "[text_voice_lang_split] Not voicing this turn: the "
                        "delivered text is a failure message, not a reply"
                    )
                    forwarded = ""
                if forwarded:
                    if forwarded != seeded:
                        logger.info(
                            "[text_voice_lang_split] Voice text from the delivered "
                            f"stream ({len(forwarded)} chars) rather than the "
                            f"on_llm_response seed ({len(seeded)} chars): the "
                            "stream is what the user actually received"
                        )
                    self._streaming_texts[event.unified_msg_origin] = forwarded
                elif seeded:
                    logger.info(
                        "[text_voice_lang_split] Kept the turn's existing voice "
                        "text: this stream contributed nothing (its whole segment "
                        "was dropped), but the turn already has text the user "
                        "received"
                    )
                else:
                    self._streaming_texts.pop(event.unified_msg_origin, None)
                await voice_utils.send_streaming_follow_up(
                    self.context,
                    self.config,
                    event,
                    event.unified_msg_origin,
                    self._streaming_texts,
                    self._filter_patterns,
                    self._tts_semaphore,
                    stream_ok=stream_ok,
                )

        event.send_streaming = _patched
        event._tvls_stream_patched = True

    @filter.on_llm_response(priority=-1000)
    async def on_llm_response(self, event: AstrMessageEvent, resp: LLMResponse):
        # -1000 so this observes text after sibling handlers (e.g. thinking-tag
        # stripping plugins) have rewritten the response.
        text = resp.completion_text
        if not text and resp.result_chain:
            text = resp.result_chain.get_plain_text()
        text = text or ""

        session_key = self._get_session_key(event)
        self._streaming_texts[session_key] = text

        if not self.config.get("enable_llm_voice_tool", False):
            return

        # `on_llm_response` fires once, when the agent produced its final
        # response. From here on, the next delivered message is the turn's last
        # one — which is where the voice is serviced. A final response with no
        # text will never be delivered, so service immediately.
        event.set_extra("_tvls_final_seen", True)
        if not text.strip():
            await self._maybe_send_turn_voice(event)

    @filter.after_message_sent(priority=999)
    async def after_message_sent(self, event: AstrMessageEvent):
        self._record_delivered_text(event)
        self._streaming_texts.pop(self._get_session_key(event), None)
        if event.get_extra("_tvls_final_seen", False):
            await self._maybe_send_turn_voice(event)

    async def _ship_turn_with_voice(
        self, event: AstrMessageEvent, result, text: str
    ) -> bool:
        """Wait for the audio, then attach it so text and voice ship together.

        Translation + TTS take a few seconds, so shipping the text first makes
        the user watch "text … long gap … voice". Holding the text for that long
        and appending the audio as `Record`s lets the pipeline send ONE message
        that carries both, so they reach the user together instead of seconds
        apart.

        Returns True when the chunks were attached to the reply chain; the
        caller returns and the pipeline ships the combined message. Every other
        outcome (disabled, timeout, failure, no voice) returns False with the
        chain untouched — the text is always sent and never lost.
        """
        try:
            hold_timeout = float(
                self.config.get("hold_text_for_voice_timeout", 20.0) or 0
            )
        except (TypeError, ValueError):
            hold_timeout = 0.0
        if hold_timeout <= 0 or self._terminated:
            return False
        if event.get_extra("_tvls_deferred_voice_sent", False):
            return False
        if event.get_extra("_tvls_pipeline_delivered", None):
            # Only a turn whose whole text is this one message can be held. If
            # anything was already shipped, the user has seen part of the reply
            # and holding the rest would just look broken.
            return False
        if not text:
            return False

        env = await voice_utils.voice_gate_env(self.context, self.config, event)
        if not env.ok:
            logger.info(
                "[text_voice_lang_split] Text shipped immediately: nothing to wait "
                f"for ({env.reason})"
            )
            return False
        tts_provider = self.context.get_using_tts_provider(event.unified_msg_origin)
        if not tts_provider:
            return False

        try:
            voice = await asyncio.wait_for(
                voice_utils.produce_voice_paths(
                    self.context,
                    self.config,
                    event,
                    text,
                    tts_provider,
                    self._tts_semaphore,
                ),
                timeout=hold_timeout,
            )
        except asyncio.TimeoutError:
            # Consume this turn's voice request: retrying at turn end would
            # translate the same text a second time, doubling the LLM + TTS
            # cost for a reply the user has already read. A dropped voice is
            # the cheaper, more predictable failure.
            event.set_extra("_tvls_deferred_voice_sent", True)
            logger.warning(
                "[text_voice_lang_split] Voice not ready within "
                f"{hold_timeout:g}s; shipping the text now and dropping this "
                "turn's voice (no retry: it would translate the same text twice)"
            )
            return False

        if not voice:
            # Translation/TTS failed. Never retry from the turn-end service (the
            # second attempt would fail the same way) but never lose the reply.
            event.set_extra("_tvls_deferred_voice_sent", True)
            logger.warning(
                "[text_voice_lang_split] Voice generation failed while holding the "
                "text; the reply ships without a voice"
            )
            return False

        for path, chunk_text in voice:
            event.track_temporary_local_file(path)
            result.chain.append(Record(file=path, url=path, text=chunk_text))
        event.set_extra("_tvls_deferred_voice_sent", True)
        logger.info(
            "[text_voice_lang_split] Voice ready: attached "
            f"{len(voice)} chunk(s) to the reply ({len(text)} chars); the pipeline "
            "ships text and voice as one message"
        )
        return True

    async def _maybe_send_turn_voice(self, event: AstrMessageEvent) -> None:
        """Send the turn's voice once, after the turn's text has been delivered.

        Every exit either spawns a voice or logs a WARNING with the reason, so
        a requested voice can never disappear silently.

        The service requires a DECORATED delivery. With
        `provider_settings.buffer_intermediate_messages` AstrBot ships the whole
        tool-loop turn as one message at the very end, so the final response can
        be produced while nothing has been delivered yet — and
        `on_llm_response` services immediately when that response is empty.
        Treating that window as terminal would reserve the single attempt and
        then skip the merged message, losing the voice; answering it from the
        `send_message_to_user` fallback would voice text the user never received
        as the reply. Neither is acceptable, so the request stays pending until
        a decorated delivery exists.
        """
        if not self.config.get("enable_llm_voice_tool", False):
            return
        if event.get_extra("_tvls_deferred_voice_sent", False):
            return
        if not event.get_extra("_tvls_voice_requested", False):
            return

        delivered = event.get_extra("_tvls_pipeline_delivered", None) or []
        text = self.delivered_voice_text(event)
        if not text or not delivered:
            logger.warning(
                "[text_voice_lang_split] Voice requested but no decorated reply "
                "has been delivered yet; keeping the request pending"
            )
            return

        # Reserve the single attempt only now: the pending window above must
        # stay retryable, a refusal below must stay consumed.
        event.set_extra("_tvls_deferred_voice_sent", True)

        try:
            env = await voice_utils.voice_gate_env(self.context, self.config, event)
            if not env.ok:
                logger.warning(
                    "[text_voice_lang_split] Voice requested but not sent "
                    f"({env.reason})"
                )
                return
            gate = self.voice_gate_for_text(text)
            if not gate.ok:
                logger.warning(
                    "[text_voice_lang_split] Voice requested but not sent "
                    f"({gate.reason}: {gate.length}/{gate.max_chars} chars)"
                )
                return
            # One line per serviced turn: makes the voiced text observable, so
            # "the voice read the merged turn" can be asserted from the log.
            logger.info(
                "[text_voice_lang_split] Voicing the turn's delivered text "
                f"({len(gate.text)} chars): '{gate.text[:50]}'"
            )
            self._spawn_voice_task(
                voice_utils.send_deferred_voice(
                    self.context,
                    self.config,
                    event,
                    gate.text,
                    self._tts_semaphore,
                    self._temp_manager,
                )
            )
        except Exception:
            logger.warning(
                "[text_voice_lang_split] Voice service failed", exc_info=True
            )

    def _spawn_voice_task(self, coro) -> asyncio.Task | None:
        """Register a background voice task; refuse after termination begins."""
        if self._terminated:
            logger.warning(
                "[text_voice_lang_split] Plugin terminating, voice request dropped"
            )
            return None
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command(
        "tvls", alias={"语音开关"}, desc="切换本会话的文本-语音分离（管理员）"
    )
    async def tvls_command(self, event: AstrMessageEvent, action: str = "status"):
        cmd = (action or "status").strip().lower()
        if cmd in ("on", "enable", "开"):
            if not await voice_utils.set_tvls_enabled(event, True):
                return event.plain_result("语音开关写入失败，请检查日志。")
            return event.plain_result("本会话文本-语音分离已开启。")
        if cmd in ("off", "disable", "关"):
            if not await voice_utils.set_tvls_enabled(event, False):
                return event.plain_result("语音开关写入失败，请检查日志。")
            return event.plain_result("本会话文本-语音分离已关闭。")
        enabled = await voice_utils.is_tvls_enabled(event)
        return event.plain_result(
            f"本会话文本-语音分离状态：{'开启' if enabled else '关闭'}\n"
            f"用法：/tvls on|off（管理员）"
        )

    async def _capture_translation_context(self, event, req) -> None:
        """Snapshot the persona and pre-turn history for the translation prompt.

        Runs inside `on_llm_request`, i.e. after the pipeline resolved the
        conversation and applied the persona, so the snapshot matches what the
        main LLM saw. Only the configured modes read anything; "off" is a no-op.
        Writes are additive: an empty later capture never erases a good one.
        """
        mode = context_utils.normalize_context_mode(
            self.config.get(
                "translate_context_mode", context_utils.DEFAULT_CONTEXT_MODE
            )
        )
        if mode == context_utils.DEFAULT_CONTEXT_MODE:
            return

        try:
            messages = context_utils.extract_recent_messages(
                getattr(req, "contexts", None)
            )
            if messages:
                event.set_extra("_tvls_context_messages", messages)
        except Exception:
            logger.debug(
                "[text_voice_lang_split] Failed to snapshot translation context",
                exc_info=True,
            )

        try:
            conversation = getattr(req, "conversation", None)
            if conversation is None:
                # Core applies no persona when there is no conversation.
                return
            resolver = getattr(
                getattr(self.context, "persona_manager", None),
                "resolve_selected_persona",
                None,
            )
            if not callable(resolver):
                if not self._persona_api_warned:
                    self._persona_api_warned = True
                    logger.warning(
                        "[text_voice_lang_split] This AstrBot version has no "
                        "PersonaManager.resolve_selected_persona; persona "
                        "injection is unavailable (context injection still works)"
                    )
                return
            provider_settings = self.context.get_config(event.unified_msg_origin).get(
                "provider_settings", {}
            )
            persona_prompt = await context_utils.resolve_persona_prompt(
                self.context,
                event,
                getattr(conversation, "persona_id", None),
                provider_settings=provider_settings,
                special_default_prompt=CHATUI_SPECIAL_DEFAULT_PERSONA_PROMPT,
            )
            if persona_prompt:
                event.set_extra("_tvls_persona_prompt", persona_prompt)
        except Exception:
            logger.debug(
                "[text_voice_lang_split] Failed to resolve the persona prompt",
                exc_info=True,
            )

    async def terminate(self):
        logger.info("[text_voice_lang_split] Plugin terminated")
        self._terminated = True
        tasks = list(self._bg_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=5.0)
        self._bg_tasks.clear()
        self._temp_manager.cleanup_all()
        self._streaming_texts.clear()
