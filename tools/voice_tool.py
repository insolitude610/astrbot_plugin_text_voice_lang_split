from dataclasses import dataclass, field
from typing import Any

from astrbot.api import FunctionTool, logger
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.astr_agent_context import AstrAgentContext

from .. import voice_utils

# Shown before the emotion taxonomy. It states the call protocol and treats
# the length limit as guidance, never as a promise: the tool runs before the
# reply exists, so only the turn-end sender can decide whether a voice is
# possible (see voice_utils.voice_gate_text).
_CALL_PROTOCOL = """HOW TO CALL THIS TOOL
1. Write your complete reply first, then call this tool once, as the last
   thing you do in that same message. Never call it before the reply exists
   and never call it twice.
2. The voice speaks the text the user receives during this turn, after the
   plugin's noise filters: fenced and inline code, URLs, markdown emphasis, a
   bracketed aside at the very start of the reply, and the user's configured
   removal patterns.
3. Length is guidance, not a promise. When that text is long (roughly more
   than {cap_clause}) the voice is usually skipped, so prefer not calling this
   tool for long replies.
4. After the tool result, output no further text. The voice is delivered by
   the system as a separate message.
5. The system decides whether a voice can be produced. Never tell the user a
   voice is coming, and never apologise for a voice that was not sent.

"""

# The reference voice and its emotion taxonomy (v1.10.1 wording, unchanged).
_VOICE_TAXONOMY = (
    "Send a voice message of your current reply. Your reference voice is ONE"
    " fixed character: gentle, soft, warm, emotionally intimate, with a light"
    " breathy quality (qi sheng). It cannot switch persona, and it reads the"
    " text the user received this turn rather than one chosen sentence, so call"
    " this tool only when that text as a whole fits the character below, at"
    " most once per reply.\n\n"
    "✅ Suitable (call the tool):\n"
    "1. Affectionate & playful — light teasing, coquettish charm, a knowing"
    " smile behind your words, intimate banter, pouting, playful (not bitter)"
    " jealousy.\n"
    "2. Tender & caring — comfort, empathy, sympathy, encouragement,"
    " gratitude, quiet affection, gentle reassurance, soft optimism.\n"
    "3. Gentle & nostalgic — tender reminiscence, fondness, being moved,"
    " quiet sincerity, mild everyday happiness, contentment.\n"
    "4. Shy & soft-spoken — embarrassment, bashfulness, fluster, being caught"
    " off guard, a small sincere apology, hesitant softness.\n"
    "5. Wistful & vulnerable — quiet melancholy, loneliness, longing, mild"
    " disappointment, regret, soft worry, mild nervousness, the feeling of"
    " being close to tears (carried by wording, never by sobbing or crying"
    " sounds).\n"
    "6. Calm & quietly curious — relaxed small talk, leisurely questions,"
    " mild surprise, gentle interest, unhurried talk about feelings.\n\n"
    "❌ Unsuitable (DO NOT call the tool):\n"
    "1. Anger, hostility, or contempt — arguing, scolding, cold sarcasm or"
    " mockery, cutting remarks (cues such as [angry] [frustrated] [upset]"
    " [disdainful] [disgusted]). This voice has no shout, no edge, no"
    " aggression.\n"
    "2. High excitement or elation — cheering, hype, loud laughter, urgent"
    " announcements ([excited] [ecstatic] [hysterical]). The warmest this"
    " voice gets is a soft [delighted] smile, not energy.\n"
    "3. Fear, panic, or acute distress — screaming, trembling, gasping,"
    " panicked breathing ([scared] [terrified] [panicked]). Boundary: mild"
    " [nervous] or [worried] is fine (see ✅5); genuine fear is not.\n"
    "4. Cold, flat, or purely informational delivery — [indifferent]"
    " [bored], detached, robotic, or news-broadcast tones. This voice always"
    " carries warmth and emotion.\n"
    "5. Authoritative, solemn, or declamatory speech — speeches, rules,"
    " formal announcements, playing a leader or a queen ([commanding]"
    " [solemn] [narrator]). Boundary: warm [confident] reassurance is fine;"
    " gravitas and chest resonance are not.\n"
    "6. Content that is data rather than talk — code, commands, logs, configs,"
    " JSON, lists, tables, formulas, URLs, file paths, step-by-step"
    " instructions, or long technical and factual explanations. Skip even when"
    " the wording is friendly, because the whole reply would be voiced.\n\n"
    "The voice layer adds restrained Fish Audio S2 cues during translation"
    " (for example [happy], [calm], [grateful], [nostalgic], [slightly sad])."
    " Never write such cues yourself in the reply text, and never rely on"
    " sound-effect cues such as [laughing], [sighing], or [sobbing] — the"
    " pipeline strips them and this voice cannot perform them.\n\n"
    "If the reply falls into any ❌ category, or only part of it fits, skip"
    " this tool. If you are unsure, skip this tool."
)


def build_description(max_chars: int) -> str:
    """Compose the tool description for the effective character limit.

    The number is guidance for the model; enforcement lives in
    `voice_utils.voice_gate_text` at send time, so the description must never
    read like a delivery guarantee.
    """
    cap = voice_utils.coerce_max_chars(max_chars)
    clause = (
        f"{cap} characters (counted after those filters)"
        if cap > 0
        else "the configured limit (there is no explicit character limit right now)"
    )
    return _CALL_PROTOCOL.format(cap_clause=clause) + _VOICE_TAXONOMY


_UNAVAILABLE_TEXT = (
    "Voice is unavailable right now, so no voice will be sent. Do not call this "
    "tool again and do not promise a voice."
)

_REFUSAL_BY_REASON = {
    voice_utils.VOICE_GATE_DISABLED: "Voice is currently disabled for this session, do not call again.",
    voice_utils.VOICE_GATE_NO_PROVIDER: _UNAVAILABLE_TEXT,
    voice_utils.VOICE_GATE_SESSION_TTS_OFF: _UNAVAILABLE_TEXT,
    voice_utils.VOICE_GATE_TTS_OFF: _UNAVAILABLE_TEXT,
}

_ALREADY_REQUESTED = (
    "A voice was already requested for this reply. Do not call this tool again."
)

_UNAVAILABLE = (
    "Voice is unavailable right now, so no voice will be sent. Do not promise a voice."
)

# The result text never tells the model to stop writing: the reply is expected to
# be complete before the call, and delivery is the system's business. v1.13.3 said
# "do not write anything else", which upstream providers turned into an empty
# completion (see the blame-split experiment).
#
# It must also not read as a promise: "when it can" keeps it aligned with the
# description's "Never tell the user a voice is coming, and never apologise for a
# voice that was not sent" — the system still decides, and may skip it.
_QUEUED = (
    "Voice request recorded. The system sends the voice as a separate message "
    "when it can."
)


@dataclass
class VoiceTool(FunctionTool[AstrAgentContext]):
    plugin: Any | None = None
    name: str = "tvls_send_voice"
    description: str = ""
    parameters: dict = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {},
            "required": [],
        }
    )

    def __post_init__(self) -> None:
        if not self.description:
            self.description = build_description(0)

    async def call(
        self, context: ContextWrapper[AstrAgentContext], **kwargs: Any
    ) -> str | None:
        """Record a voice request, or explain truthfully why there is none.

        The tool runs before the reply is complete, so it must NOT decide the
        length question: it only refuses what is already certain (unavailable
        environment, or text already delivered that is already over the cap).
        Everything else is answered as a request, never as a promise.
        """
        event = context.context.event
        if event.get_extra("_tvls_voice_requested", False):
            return _ALREADY_REQUESTED

        plugin = self.plugin
        if plugin is not None:
            try:
                env = await voice_utils.voice_gate_env(
                    plugin.context, plugin.config, event
                )
                if not env.ok:
                    logger.info(
                        f"[text_voice_lang_split] Voice tool refused ({env.reason})"
                    )
                    return _REFUSAL_BY_REASON.get(env.reason, _UNAVAILABLE)

                delivered = plugin.delivered_voice_text(event)
                if delivered:
                    gate = plugin.voice_gate_for_text(delivered)
                    if gate.reason == voice_utils.VOICE_GATE_TOO_LONG:
                        logger.info(
                            "[text_voice_lang_split] Voice tool refused "
                            f"(too_long: {gate.length}/{gate.max_chars} chars)"
                        )
                        return (
                            "Voice will NOT be sent: the text already delivered "
                            f"is {gate.length} characters, over the "
                            f"{gate.max_chars}-character limit. Do not promise a "
                            "voice."
                        )
            except Exception:
                logger.warning(
                    "[text_voice_lang_split] Voice tool gate failed; refusing",
                    exc_info=True,
                )
                return _UNAVAILABLE

        event.set_extra("_tvls_voice_requested", True)
        # Record whether the reply had already been written when the tool ran.
        # On conversation 54 that ordering is the duplicate condition (6/6
        # recall, 0/42 false positives), so the delivery layer uses it to decide
        # what it may suppress. It is also what makes the early voice prefetch
        # possible: when the reply is already delivered, its text is complete
        # and translating it now overlaps the model's post-tool step.
        logger.info(
            "[text_voice_lang_split] Voice tool recorded a request "
            f"(reply_written_before_tool="
            f"{bool(event.get_extra('_tvls_text_seen', False))})"
        )
        if plugin is not None:
            try:
                plugin.start_voice_prefetch(event)
            except Exception:
                logger.warning(
                    "[text_voice_lang_split] Voice prefetch could not start; the "
                    "turn will be voiced after the stream finishes",
                    exc_info=True,
                )

        # 正文在调用之前就已经投递完毕：语音交给 send_streaming_follow_up，
        # 本轮到此为止，不再让模型写第二段。
        #
        # 返回 None 是 AstrBot 官方支持的「工具直接发消息」写法：
        #   astrbot/core/astr_agent_runtime/tool_executor.py  -> resp is None 时 yield None
        #   astrbot/core/agent/runners/tool_loop_agent_runner.py:1937
        #       elif resp is None: ... _transition_state(AgentState.DONE)
        # 于是 Agent Loop 立即结束，不会再发第二次模型请求。
        #
        # 为什么必须这么做：那第二次请求没有任何信息价值（正文已经在
        # _tvls_stream_text 里发完了），却会把整段上下文再送去判定一次。
        # 2026-12-15 00:42（会话 54）实测：第一次请求正常出字 37 token，
        # 工具之后那次被上游判 400 content_policy_violation，AstrBot 降级到
        # deepseek 又补了一句「收到啦，主人别急喵~」，用户侧看到/听到的是
        # 两个模型各说一半拼起来的一段话。文字层无解——v1.13.3 试过用提示词
        # 让模型别再写，上游直接把整轮变成空回复；只有结构层能真正省掉这次请求。
        #
        # clear_result() 是必要的：executor 在 resp is None 分支里会
        # `if res := event.get_result(): await event.send(...)`，正文若仍挂在
        # 结果上会被当成 tool_direct_result 再发一遍。
        if bool(event.get_extra("_tvls_text_seen", False)):
            event.clear_result()
            logger.info(
                "[text_voice_lang_split] Voice tool ends the turn after delivery "
                "(reply_written_before_tool=True): no post-tool LLM step"
            )
            return None

        return _QUEUED
