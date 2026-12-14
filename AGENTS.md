# AGENTS.md

## Architecture

AstrBot plugin that translates LLM text before TTS, enabling display in one language and speech in another. Three pipeline hooks + one voice owner per mode:

| Mode | Hook | Mechanism |
|------|------|-----------|
| Non-streaming (tool OFF) | `@filter.on_decorating_result(priority=999)` | Filter → translate → TTS → append `Record` → set `GENERAL_RESULT` |
| Non-streaming (tool ON) | `on_decorating_result` + `on_llm_response(priority=-1000)` + `after_message_sent(priority=999)` | Decoration delivers **text only** (and always sets `GENERAL_RESULT`, which blocks the built-in TTS). `on_llm_response` marks `_tvls_final_seen`; the `after_message_sent` that follows services the voice from the **delivered** text. An exact all-plain repeat of the delivered text after a tool call is suppressed and the voice is serviced immediately |
| Streaming | `@filter.on_llm_request` → `@filter.on_llm_response` | `on_llm_request` patches `event.send_streaming`; the wrapper runs the voice follow-up after the stream (`stream_ok` guards a failed stream) |

Key: `on_decorating_result` does NOT fire for `STREAMING_RESULT` (`result_decorate/stage.py:134-135` returns immediately), but it DOES fire for `STREAMING_FINISH` (`stage.py:137` sets `is_stream=True` and the hooks still run — that is where the repeated "pre-send event hook may not work correctly" warnings come from). `after_message_sent` fires ONLY from `respond/stage.py:412`, which is unreachable for both `STREAMING_RESULT` (returns at `:313`) and `STREAMING_FINISH` (returns at `:208-210`, before `:412`). So streaming keeps its own owner — and, conversely, the non-streaming gate in `on_decorating_result` is the less-exercised of the two here; it remains the only seam for `stream_to_general` platforms (`internal.py:302-305`, `:429-439`). On platforms with `support_streaming_message=False` (e.g. aiocqhttp) `_ship_turn_with_voice` is still reachable under `streaming_response=true` + `"turn_off"`.

Consequence: every outbound change on the streaming path has to happen inside the
patched `event.send_streaming` — that wrapper is the last hook before the platform
adapter. It currently drops two things (v1.13.3): AstrBot's benign
`EmptyModelOutputError` chain (the "LLM 响应错误: ... empty model output" tail
appended after a deliberately silent tool turn) and the reply the model re-emits
after `tvls_send_voice` (same policy as `_suppress_duplicate_tool_text`, which
still covers the non-streaming path).

Note: QQ个人号 buffers streaming API text and sends all at once — AstrBot treats this as non-streaming, so `on_decorating_result` fires.

## Pipeline hook order

```
OnLLMRequestEvent → on_llm_request (reset turn state, patch send_streaming)
    ↓
ProcessStage { agent runs } ── per step: decorate → respond(send) → after_message_sent
    ↓                         (so a step's text is delivered BEFORE its tool call)
Tool execution ─ loop continues until the final response
    ↓
on_agent_done → on_llm_response (fires ONCE: final/abort response, before its delivery)
    ↓
ResultDecorateStage → RespondStage → after_message_sent (the turn's last message)
```

## Voice tool mode (`enable_llm_voice_tool`) — the current design

### One voice owner
`on_decorating_result` always sets `result.result_content_type =
GENERAL_RESULT` + `use_t2i_ = False`. That single flag stops AstrBot's built-in
TTS from reading the same reply (`is_llm_result()` becomes False) and marks the
message as already decided. The plugin's own voice is produced **once**:

```
hold > 0, final message, voice requested, nothing delivered yet
    → decoration waits for the audio, then appends `Record`s to that message
otherwise
    → on_llm_response (priority=-1000): _tvls_final_seen = True
      after_message_sent (final msg): record shipped text, then service
```

### Why the tool cannot promise

`VoiceTool.call()` runs *before* the reply exists (AstrBot yields the assistant
text of a step before executing its tool calls), so it cannot know the final
length. It therefore:

- refuses only what is already certain: unavailable environment
  (`voice_gate_env`), or already-delivered text already over `tts_max_chars`
  (monotonic);
- otherwise records `_tvls_voice_requested` and answers "Voice request
  recorded. The system sends the voice as a separate message when it can." —
  the "when it can" is load-bearing: without it the result text becomes a
  delivery promise, which the description's item 5 forbids the model to make;
- is idempotent: a second call is refused without changing state.

The result texts must never contain a "stop writing" order (v1.13.3 shipped
`"…Do not write anything else."`; upstream providers turned that instruction
into an empty completion — see the blame-split experiment). `tests/test_voice_tool.py`
asserts their absence in every result text and pins the required leftovers
("do not call this tool again", "do not promise a voice").

The description (`build_description(max_chars)` in `tools/voice_tool.py`) states
the length as **guidance**, tells the model to write the whole reply first and
call once, and to write nothing afterwards. `main.initialize()` rebuilds it from
the live config, so the model sees the current cap.
**Its item 4 (`"After the tool result, output no further text."`) is deliberately
left unchanged in v1.13.4**, together with its delivery-toned second sentence:
the blame-split experiment held the `tools` definition constant, so no evidence
exists about what changing it does to the empty-completion rate, and it is
model-visible prompt text. Recorded as a known residue in `CHANGELOG.md`.

### Holding the text until the audio exists (`hold_text_for_voice_timeout`)

Translate + TTS need a few seconds, so shipping the text immediately makes the
user watch "text … long gap … voice". When `hold_text_for_voice_timeout > 0`
(default 20 s ≈ 3× the measured audio-ready time of **4.97–6.12 s**
(translate 2.27–3.41 s + TTS 2.12–2.89 s, upload excluded); a timeout delays
the text by the full timeout **and** drops the turn's voice, which is worse
than not holding at all for that turn — but never pays a second translate +
TTS) **and** the decorated
message is the turn's only one (`_tvls_final_seen` set, no
`_tvls_pipeline_delivered` yet, voice requested, environment and cap gates pass),
`on_decorating_result` generates the audio first (bounded by that timeout), then
appends the chunks as `Record`s to the reply chain and returns; the pipeline
ships ONE message that carries text and voice together.

Rules that keep this safe:

- **The reply is never lost.** The chain is never cleared: timeout, failure,
  missing provider and hold=0 all return False with the chain untouched, so the
  pipeline sends the text exactly as it would have. A timeout and a generation
  failure additionally reserve `_tvls_deferred_voice_sent`, so the turn-end
  service never retries the work.
- **A timeout drops the voice; it never generates twice.** Re-running translate
  + TTS at turn end would translate the same text a second time for a reply the
  user has already read, so the request is consumed and the turn ships text
  only; the config hint says so.
- **Only whole turns are held.** A turn whose first bubble already shipped is
  never held (`_tvls_pipeline_delivered` non-empty) — holding the remainder of a
  half-delivered reply looks broken.
- **The plugin sends nothing itself.** The combined chain goes through
  `RespondStage`, so later decorators, `use_t2i_`/`use_markdown_` and the
  sibling `after_message_sent` hooks all run normally; each audio chunk is
  tracked with `event.track_temporary_local_file`, so the pipeline deletes it.
- **`_collapse_verbatim_repeat` has one accepted narrow false-positive.** A reply
  that happens to be one sentence duplicated verbatim (≥8-char halves, seam
  after `。？！?!~…`) is collapsed. Gating on tool mode + requested voice +
  producible voice only lowers the odds; it is not a proof. Accepted, because
  the alternative (a repeated sentence) is the far more common case here.

### Delivered-text accounting

`after_message_sent` reads `event.get_result()` — still the chain RespondStage
shipped (`clear_result()` runs right after the hook), so sibling handlers'
rewrites are already applied. It appends the filtered `Plain` text to
`_tvls_pipeline_delivered` and marks the result object with
`_tvls_confirmed` (dataclass, no slots — **do not use `id()` as a token**).

`TextVoiceLangSplit.delivered_voice_text(event)` is the single authority for
"what would a voice say": the accumulated shipped text, and only when that is
empty, `_send_message_to_user_current_session_plain_texts`. **Never concatenate
the two** — the user received them as separate messages.

### Turn state (event extras, reset in `on_llm_request`)

| Extra | Set by | Purpose |
|-------|--------|---------|
| `_tvls_decorated` | first text-bearing decoration | later steps must not re-voice or re-translate |
| `_tvls_pipeline_delivered` | `after_message_sent` | the text the user actually received |
| `_tvls_final_seen` | `on_llm_response` | the next delivered message is the turn's last |
| `_tvls_voice_requested` | `VoiceTool.call()` (accepted) | LLM asked for a voice |
| `_tvls_deferred_voice_sent` | the service / streaming wrapper | request consumed exactly once |

`on_llm_request` **resets** all five (a follow-up turn can reuse the event) and
logs a `WARNING` if the previous turn left a request unserved.

### Every refusal is logged

The service never ends silently: no decorated delivery yet (kept **pending**,
not consumed), `voice_gate_env` failure, `voice_gate_text` failure (`empty` /
`too_long` with both numbers), translation/TTS failure and a partially-sent
voice all log at `WARNING`. A dropped voice is therefore always visible in the
log.

### Invariants — do not break these

1. **One verdict function.** All consumers (tool, service, streaming follow-up,
   inline path) go through `voice_utils.voice_gate_text` /
   `voice_gate_env`. Never re-implement the emptiness/cap comparison.
2. **Tool mode never voices inline**, and every early return in tool mode sets
   `GENERAL_RESULT` + `use_t2i_ = False`. Otherwise the built-in TTS reads the
   reply a second time.
3. **Never call `event.clear_extra(<key>)`.** `AstrMessageEvent.clear_extra(self)`
   takes no argument (it wipes every extra); use `set_extra(key, None)`.
   v1.7.0–v1.12.0 got this wrong and the `TypeError` silently disabled the
   whole deferred-voice path.
4. **The voiced text is the delivered text, from one source.** Do not snapshot
   text at decoration time (it may be a prefix, or pre-sibling-cleanup) and do
   not merge `send_message_to_user` text into the shipped text. The
   `send_message_to_user` fallback in `delivered_voice_text()` is **never a
   service source**: `_maybe_send_turn_voice` requires `_tvls_pipeline_delivered`
   to be non-empty, so text the user never received as the reply is never voiced.
5. **One request, at most one attempt — but only once there is text to speak.**
   `_maybe_send_turn_voice` first requires a decorated delivery
   (`_tvls_pipeline_delivered` non-empty) and only then reserves the attempt with
   `_tvls_deferred_voice_sent`. With `buffer_intermediate_messages` the whole turn
   ships as one message at the end, so `on_llm_response` can fire on an **empty**
   final response while nothing has been delivered yet — that window must stay
   **retryable** (reserving there would skip the merged message and lose the
   voice). A refusal *after* the reservation must stay **consumed**.
6. **The plugin never rewrites user-visible content, with three narrow exceptions.**
   Message count belongs to AstrBot (`buffer_intermediate_messages`); a plugin
   cannot remove the pre-tool message. (a) In tool mode with a requested voice,
   an all-plain second message that exactly repeats the last delivered text is
   suppressed (and the voice is serviced from the delivered text). (b) In the
   same mode, a reply the model emitted twice inside ONE merged message is
   collapsed: `_collapse_verbatim_repeat` only touches exact halves of at least
   8 characters whose seam follows a sentence terminator (`。？！?!~…`), so
   laughter and stutters survive; a sibling plugin (`meme_manager`, priority
   99999) normalizes adjacent plains into one component before this hook runs,
   so the duplicate has to be handled on the text. Both exceptions require the
   voice environment and the turn-level gate to allow a voice, and neither ever
   touches media, reorders content or edits conversation history.
   (c) **Dropped AstrBot's benign "empty model output" tail** — see the block
   below. Only a chain whose every component is `Plain` *and* whose whole
   concatenated text is family-exact is dropped whole; a chain that carries body
   text (same `Plain` or a preceding one) or any media can never match, so a
   reply is never lost and nothing is ever partially rewritten.
   (d) **Dropped a restatement the model re-emitted after `tvls_send_voice`**,
   streaming and inside one bubble: only when the held text is an exact copy, a
   prefix, a suffix, or a NEAR-copy (≤ `_MAX_NEAR_DUP_EDITS` = 2 edits) of the
   text the user already read. Every shape dropping it removes zero new
   information. Paraphrases are **not** covered and stay visible — see
   "Duplicate restatements after the voice tool" for the measurement that draws
   that line and for the remaining fix options.

### The benign "empty model output" tail (`_should_swallow_empty_tail`)

In voice-tool mode the model is *instructed* to stay silent after
`tvls_send_voice`, so an empty final completion is the protocol working as
designed — but AstrBot reports it as a failure. Three conditions must hold
together before the plugin drops it:

1. `_is_benign_empty_tail(chain)` — the WHOLE chain is exactly one of the two
   reachable terminal texts:
   `All available chat models are unavailable.`,
   `All chat models failed: EmptyModelOutputError: …`,
   `…completion has no usable output…`. **Every other
   `All chat models failed: <ExcType>` is a REAL failure and stays visible** —
   `APIConnectionError`, `APITimeoutError`, `PermissionDeniedError`,
   `InternalServerError` and `RateLimitError` are all pinned as kept by tests.
2. `_tvls_voice_requested` — the model asked for a voice this turn.
3. Body text was already delivered this turn (streaming: the wrapper's
   `delivered`; non-streaming: `_tvls_pipeline_delivered`). **On a cold turn
   where nothing reached the user the tail stays visible** — a silent turn is the
   real failure and must be diagnosable.

A drop logs at `WARNING` with the UMO, the delivered length and the dropped
text, so "the protocol stayed quiet" is distinguishable from "a real failure was
swallowed" after the fact.

Known boundaries:

- The provider swallows the terminal exception (`openai_source.py:696-703`), so
  `finish_reason=content_filter` and parse failures degrade into the same bare
  text and are dropped too when (2)+(3) hold. That path has fired 0 times in
  this install (theoretical).
- Only two competing terminal texts are on the family. Anthropic/Gemini/Responses
  word it differently (`Anthropic completion has no usable output.`) and their
  text never reaches the user unwrapped by the runner, so it stays visible.
- **A body+tail arriving as ONE `Plain` is deliberately not covered.** That shape
  is produced by a sibling plugin editing the chain (`combine_messages` in this
  install), not by core, and trimming it would mean rewriting user-visible text.
  Left visible on purpose.
- **`buffer_intermediate_messages=true` + non-streaming under-swallows.** The body
  is buffered and flushed *after* the error chain (`astr_agent_run_util.py:274-309`),
  so condition 3 reads empty and the tail stays visible. That direction is safe
  (never over-swallows) and the live install is streaming anyway
  (`support_streaming_message` defaults True), so it is recorded rather than fixed.
- Hit rate in this install is unmeasured: the family texts never reached either
  seam in the 5 days of log available. This is a defensive fix for the observed
  terminal texts, not a measured regression fix.


## Duplicate restatements after the voice tool

The model writes its reply in the step that calls `tvls_send_voice`, then writes
it again after the tool result. Two copies then land in **one bubble** (the
adapter closes the bubble on the tool boundary but the plugin sees one filtered
pass). Measured on conversation 54 in this install:

| Date | Shape | Edit distance | Dropped? |
|------|-------|---------------|----------|
| 12-03 (6 pairs) | paraphrase — diverges at char 1..18 | 13–34 | no |
| 12-05 14:26 | suffix (`喵~`) | suffix rule | yes |
| 12-08 09:35 | one word dropped (`再慢慢`) | 1 | yes |
| 12-09 14:06 | one char swapped (`撕` → `抠`) | 1 | yes |
| 12-09 & earlier (17 pairs) | exact copy | 0 | yes |

The separating statistic is **edit distance, not similarity**. Across the 27
measured adjacent-segment pairs every restatement is 0 or 1 edits away, every
genuinely different segment is 13 or more. Similarity cannot do this job —
lowest real duplicate 0.382 vs most similar legitimate pair 0.411, overlapping —
which is why v1.13.9 rejected a similarity-threshold fix and why that rejection
stands. `_is_near_duplicate` is wired into both `_filtered`'s per-chunk decision
and the stream-end `held` release; dropping the duplicate also repairs the
voice, because 60+60 chars crosses the 98-char cap (`too_long: 118/98` on the
12-09 turn, which had no audio at all).

**What is still open, in the order it should be attempted:**

1. **Protocol: call-first.** Measured 0/7 duplicates on call-first turns against
   6/6 on write-first (whole-corpus, 48 voice-tool calls). The model would call
   the tool *before* writing, so no text is delivered twice. Not done because it
   is a model-visible prompt change and it weakens the tool's ability to refuse
   over-long text (the reply does not exist yet when the tool runs). The
   `reply_written_before_tool` log line is the measurement that would gate it.
2. **Framework: stop converting an ordered-silence `EmptyModelOutputError` into
   a provider fallback.** A share of the restatements is not the model's fault:
   the empty step is retried against a fallback provider which then writes the
   sentence a second time. The plugin cannot veto provider retries.
3. **Do not retry a fuzzy delivery-layer suppressor** for the paraphrase class.
   It deletes text the user may have needed (3 of 52 legitimate pairs score at or
   above the lowest real duplicate). The near-copy rule above is deliberately
   narrower and does not reopen this.

## Streaming voice mechanism (v1.5.0+)

`_ensure_stream_patch(event)` monkey-patches `event.send_streaming`. It is called
from **two** hooks and is idempotent via `_tvls_stream_patched`:

| Hook | Why |
|------|-----|
| `on_waiting_llm_request` | **The reliable install point on 4.30.** Dispatched at `agent_input.py:433` inside `prepare_agent_input`, called from `internal.py:133` — strictly before `set_result`/`yield` at `internal.py:192-198`, hence strictly before `respond/stage.py:301`. |
| `on_llm_request` | Additive, for runtimes that only dispatch this hook (dify/coze/dashscope/deerflow, `third_party.py:353`). Also owns `_reset_turn_state` and `_capture_translation_context`. |

**Why the waiting hook is required (v1.13.9).** AstrBot 4.30 dispatches
`OnLLMRequestEvent` from the *background turn task*
(`astr_agent_runtime/main_agent/builder.py:234-243`, reached via
`agent/runtime.py:445`'s `asyncio.create_task(execute())`), so `on_llm_request`
could run **after** `RespondStage` had already resolved and invoked
`await event.send_streaming(...)` at `respond/stage.py:301`. Rebinding an
attribute cannot wrap a coroutine that is already running, so the wrapper never
ran. Evidence from `astrbot.log`, one event object:

```
23:33:08.214  respond.stage:241  Prepare to send / Applying streaming output
23:33:11.321  [TVLS-DIAG] on_llm_request ENTER id(event)=2682010054880
23:33:20.962  Agent 使用工具 (same event id)
```

Corroboration: `Streaming: translating` appears **0** times across the 19 voice
turns of 2026-12-03, but **71** times across the 71 voice turns of 11-26..12-02
(`respond.stage:237` → `:241` line-number shift marks the 4.29.4→4.30.0 change).

The handler must return `None` and must never call `stop_event()`:
`call_event_hook` discards return values and reports "stopped" as
`event.is_stopped()` (`context_utils.py:189`), and `agent_input.py:433` treats a
truthy result as "reject this input" — the user's message would be dropped.

```python
async def _patched(stream, *args, **kwargs):
    stream_ok = False
    try:
        await original(stream, *args, **kwargs)
        stream_ok = True
    finally:
        await voice_utils.send_streaming_follow_up(..., stream_ok=stream_ok)
```

Guarded by `_tvls_stream_patched` to prevent double-patching. The wrapper is the
single streaming voice owner: it consumes `_tvls_deferred_voice_sent` **only
after a successful send**, warns on a partial send, and skips the voice entirely
when `stream_ok` is False (the user never received the text).

### Tool-call-time voice prefetch (v1.13.13)

`prefetch_voice_during_stream` (default true) starts translate+TTS when
`tvls_send_voice` is called. The tool runs while the turn's single stream is
still being consumed, and on the measured write-first turns the reply has
already been delivered at that moment (`reply_written_before_tool=True`), so the
work overlaps the model's post-tool step — 10-16 s of pure waiting in the
2026-12-14 measurement (00:48-00:50: voice arrived 14/42/12 s after the text).

Wiring: the wrapper publishes `_tvls_stream_text` from `_remember()` (the same
place it sets `_tvls_text_seen`), `VoiceTool.call()` calls
`plugin.start_voice_prefetch(event)`, and `voice_utils` owns the task.

Rules that keep it safe:

- **The wrapper still owns delivery, and still speaks the FINAL text.**
  `send_streaming_follow_up` reuses the audio only when
  `VoicePrefetch.text == gate.text` (both `voice_gate_text`-filtered). Any
  difference discards the audio and rebuilds it, so a reply the model extends
  after the tool call can never be voiced from stale text (invariant 4 holds).
- **One attempt.** A failed prefetch is not retried at stream end — the turn
  ships text only, the same semantics as v1.13.5's "consume the request".
- **Nothing leaks.** `discard_voice_prefetch` is idempotent and runs in the
  wrapper's `finally`; a cancelled task deletes partial files through
  `produce_voice_paths`'s `BaseException` branch; only audio that is actually
  sent goes through `event.track_temporary_local_file`.
- **No wrapper, no prefetch.** `start_voice_prefetch` returns early unless
  `_tvls_stream_patched` is set: without the wrapper nothing would consume the
  audio or free it (the 4.30 install-order failure mode).
- **Call-first turns are unchanged**: no text exists at tool time, so there is
  nothing to prefetch and the stream-end path translates as before.

## `_strip_thinking` regex — CRITICAL

```python
text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL)
text = re.sub(r"^.*?\s*response", "", text, flags=re.DOTALL)
```

The `\s*response` pattern strips DeepSeek-R1's ` response` separator. **Do NOT change to `\s*\presponse`** — `\p` is invalid in Python 3.12 regex and will crash `_strip_thinking` silently (caught by `except Exception` in `_translate_text`, causing all translations to fail).

## `is_llm_result()` guard — DO NOT REMOVE

Line 240: `if not result.is_llm_result(): return`. This deliberately excludes:
- **Proactive chat messages** (they're `GENERAL_RESULT` and have their own TTS)
- **Command responses** (`/provider list`, etc — should never be voiced)

v1.5.2 attempted to replace this with chain inspection and was immediately reverted — it would have caused double TTS with proactive chat and unwanted TTS on command output.

## Emotion tags — English only

FishAudio S2 uses natural-language `[bracket]` cues. English words are recognized; Japanese words (`[嬉しい]`) are spoken as text.

### Modes and the cue-free default (v1.11.0)

`emotion_intensity` selects a **markup syntax family**, not an intensity ramp. The default is `universal_safe`, which emits **no markup at all**, because the plugin cannot know whether a user's TTS provider interprets cue markup or reads it aloud. `auto`, `expressive`, and `restrained` keep their pre-v1.11.0 text byte-for-byte for Fish Audio S2 users; `drama3` is new for the Drama 3 model.

| Mode | Markup emitted | Intended TTS |
|------|----------------|--------------|
| `universal_safe` (default) | none | any provider |
| `drama3` | `[free-form direction]`, source-grounded `[sound]`, paired `<whisper>…</whisper>` | Fish Audio Drama 3 |
| `auto` / `expressive` / `restrained` | 24-tag S2 emotion list | Fish Audio S2 family |

`prompts._normalize_mode` is the single source of truth. **Unknown, empty, or malformed values fall back to `universal_safe`, never to a cue-emitting mode** — a broken config must not silently start writing markup into speech. `translate.py` passes `"universal_safe"` as its `config.get` default so a config missing the key agrees with the schema.

`_EMOTION_POLICIES` and `_EMOTION_SYSTEM_LINES` are parallel dicts: every key must exist in both, and `tests/test_translation_prompt.py::test_all_declared_modes_dispatch` enforces one distinct policy block per mode.

### What each design choice protects

- **`universal_safe` has no `[` or `<` anywhere in its text.** The test asserts this literally; keep it true when editing.
- **`drama3` keeps the phoneme ban and the no-nesting / no-stacking bans.** Only the sound-effect ban is intentionally relaxed.
- **Sound markers in `drama3` are strict: source-grounded only.** The model may modulate *how* a line is spoken but must not invent events or ambience. This is the `Never fabricate performance content` rule; do not soften it without the user asking.
- **Legacy modes are frozen.** `tests/test_split_parity.py` compares `_EMOTION_POLICY_RESTRAINED/_AUTO/_EXPRESSIVE` and the three legacy `_EMOTION_SYSTEM_LINES` entries against the pre-refactor implementation. New modes must be purely additive; `test_new_models_are_purely_additive` pins the added key set to exactly `{universal_safe, drama3}`.

### Paired inline tags vs. sentence splitting — CRITICAL

`text_utils.split_sentences` splits on sentence-end punctuation, and each chunk becomes a **separate TTS request**. Splitting inside `<whisper>…</whisper>` would separate the halves, losing the effect or making the tag audible. Two mechanisms prevent that:

1. `_tag_spans` + `_text_mask` mark every character inside a recognized paired tag as unbreakable, computed **once on the full text** so offsets stay valid across hard breaks (each break advances `start` into the same original string).
2. `_break_position` prefers a space before the cap, then the first usable space at any later position (a longer chunk beats a broken tag), then falls back to `limit` so the caller always makes progress.

Recognized tags: `whisper`, `emphasis`, `soft`, `fast`, `slow`, `stress`, `forceful`. A tag spanning a sentence end merges those sentences into one chunk by design. An unclosed tag is not special-cased — the splitter must never hang or drop text on malformed model output.

### Leading cue stripping — why position zero is special

`text_utils.strip_leading_cues` removes `[cue]` markup at the very start of a reply (including stacked cues like `[calm][whispering]`), because the prompt always places a cue immediately before the words it governs and never at position zero. A leading bracket is therefore a model violation, and removing it keeps a violating reply speakable on providers that accept no markup.

Rules that must hold:
- Only a **leading** cue is removed. A cue later in the text is deliberate semantics and must survive, because only the TTS model can interpret it.
- Paired `<tag>` markup is never touched here.
- A bracket that is data, not a cue (e.g. a list like `[1] 通过`), is not leading and must not be touched.
- This runs inside `filter_text_for_tts`, i.e. **before translation**, so it acts on the LLM's raw reply.

## Translation reference context (v1.12.0)

`translate_context_mode` adds optional persona / recent-conversation reference blocks to the translation prompt. Default `off` keeps the prompt byte-identical; `tests/test_split_parity.py` and `tests/test_translation_context.py` both lock that.

### Capture point — MUST stay in `on_llm_request`, BEFORE the stream-patch guard

`_capture_translation_context` snapshots `req.contexts` and resolves the persona inside `on_llm_request`:

```
build_main_agent → collect_initial_request (req.contexts = conversation.history)
                 → _decorate_llm_request → _ensure_persona_and_skills (persona applied)
OnLLMRequestEvent → plugin on_llm_request (capture here)
```

Because the snapshot is taken before the runner adds the current user turn, `req.contexts` is exactly the *previous* rounds. The capture call must stay before the `_tvls_stream_patched` early return: that guard fires on repeat calls, and every voice path (non-streaming / streaming follow-up / deferred voice) reads the snapshot from the same event object.

### Rules that must hold

- **`_no_save` records are excluded.** Core prepends persona `begin_dialogs` to `req.contexts` as `{"role": ..., "content": ..., "_no_save": True}` (`persona_mgr.py`); treating them as real history would push real rounds out of the window. system / tool / `_checkpoint` roles and non-text content are dropped too.
- **Persona resolution mirrors core inputs** — `umo`, `conversation.persona_id`, `platform_name`, `provider_settings` (only passed when the installed resolver accepts it, probed via `inspect.signature`). No conversation → no persona, exactly like core. WebChat special default (`resolve_selected_persona` returns persona `None`) falls back to `CHATUI_SPECIAL_DEFAULT_PERSONA_PROMPT` (imported defensively). There is no `get_default_persona_v3` fallback: substituting a persona the LLM never used is worse than injecting none.
- **Old AstrBot:** a missing `resolve_selected_persona` logs one warning and injects no persona; only `persona_context` can still inject history, `persona` injects nothing. Never pretend persona injection worked.
- **Third-party runners** (dify / coze / dashscope) build a bare `ProviderRequest` with no `conversation` and never populate `contexts` (`third_party.py`), so they inject nothing at all — plain translation. Only the local Agent Runner has local history.
- **Writes are additive:** an empty later capture never clobbers a good snapshot.
- **Fail-closed config:** unknown/empty/mistyped `translate_context_mode` → `off`; invalid rounds → 5 (clamped to 20); invalid budget → 2000 (`0` = unlimited, a positive value below `MIN_CONTEXT_CHARS=200` is raised to 200 so the tail-truncation fallback cannot emit a mid-word fragment). A broken config must never start sending persona/chat content to the translation provider.
- **Budget:** the rendered body never exceeds `translate_context_max_chars`; oldest lines are dropped first, then the tail of a single oversized message is kept.
- **Empty blocks must keep the legacy bytes.** `build_translation_prompt(..., persona_block="", context_block="")` and `build_translation_system_prompt(line)` are byte-identical to v1.11.0; the guard sentence and the extra system-prompt line appear only when a block is non-empty.

### Pure-module boundary

`context_utils.py` imports only `inspect` and `prompts` — no AstrBot — so the formatting rules are testable with plain `python`. AstrBot-facing capture lives in `main.py`; `translate.py` only calls `build_reference_blocks(config, event)` and swallows failures with a debug log.

### Anti-leak posture

The blocks are framed as reference data, and a guard sentence immediately before `Source text:` restates it. This is prompt-level only — it cannot be proven locally without a live provider. Do not claim it is verified; treat a leaked or answered context as a known residual risk.

## `GENERAL_RESULT` side effects

Setting `result.result_content_type = ResultContentType.GENERAL_RESULT`:
- ✅ Blocks built-in TTS (`is_llm_result()` returns False)
- ❌ Breaks segmented replies (`is_model_result()` returns False)
- ❌ RespondStage extracts and sends `Record` components first → voice arrives before text

In tool mode this flag is set on **every** message the plugin decorates (not
only the over-cap ones), because the plugin's voice is delivered later as its
own message. So segmented replies / splitter processing / plugins that read
`is_model_result()` are affected for every tool-mode reply — see the README
caveat.

**Decision:** Segmented replies are documented as mutually exclusive with this plugin. Users choose one or the other.

## Cap semantics

`tts_max_chars` is measured on the **turn's accumulated delivered speakable
text** (`voice_gate_text`), not per message: the voice speaks what the user
received in this turn, and a multi-step tool turn adds up. This is a deliberate
change from the pre-v1.13 per-message check; the schema hint, README and
CHANGELOG all say so. "Delivered" excludes text the plugin cannot see
(`tool_direct_result`, platform drops, `forward_threshold` merged forwards) and
tool-status messages sent by core inside the agent loop.

## `on_llm_response` — result_chain fallback

Coze, Dify, DashScope runners put text in `resp.result_chain` instead of `resp.completion_text`:

```python
text = resp.completion_text
if not text and resp.result_chain:
    text = resp.result_chain.get_plain_text()
```

## Import paths (non-obvious)

```python
from astrbot.core.message.message_event_result import ResultContentType  # NOT in astrbot.api.all
from astrbot.core.star.session_llm_manager import SessionServiceManager
from astrbot.core.agent.run_context import ContextWrapper  # for FunctionTool.call()
from astrbot.core.astr_agent_context import AstrAgentContext  # generic param for FunctionTool
from astrbot.api import FunctionTool
```

## Tool registration pattern

```python
@dataclass
class VoiceTool(FunctionTool[AstrAgentContext]):
    plugin: Any | None = None
    name: str = "tvls_send_voice"
    description: str = ""          # filled by build_description(max_chars)
    parameters: dict = field(default_factory=lambda: {
        "type": "object", "properties": {}, "required": [],
    })

    async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs) -> str:
        event = context.context.event   # AstrMessageEvent via agent context
        # gate → record the request (never promise delivery)
```

Register in `initialize()` via `self.context.add_llm_tools(tool_instance)`;
`initialize()` also assigns `tool.description = build_description(cap)` because
AstrBot reads `description`/`active` when it builds the request, so mutating
after registration is effective. Toggle `tool.active` to show/hide from the LLM.

## Config schema gotcha

`_conf_schema.json` types: `int`, `float`, `bool`, `string`, `text`, `list`, `file`, `object`, `template_list`. `"integer"` → `TypeError`.

**Dropdown selects:** a `string` field with an `options` array renders as a dropdown. `labels` is an optional parallel array — the dashboard shows `labels[i]` and stores `options[i]` (`ConfigItemRenderer.vue: getSelectItems`, indexes aligned, falls back to the raw option when a label is missing). Neither array is validated by the backend, so a typo'd option silently becomes an unselectable value that resolves to the fallback mode.

`tests/test_translation_prompt.py` guards this: `test_schema_offers_exactly_the_supported_modes` pins the option set to the implemented modes, the default to the first entry, and the label/option lengths; `test_only_the_default_mode_is_cue_free` enforces the schema's promise that only the first option emits no markup.

## Tests

Fourteen test suites, all in `tests/`, all tracked (the `.gitignore` says why:
a "green" claim has to be reproducible from a checkout). They must run against
the **production** modules — v1.13.0 rewrote `tests/test_voice_tool.py` and
`tests/test_smoke.py` because the old harness copied the tool implementation and
used a synchronous `MagicMock` for `get_audio`, so a swallowed `TypeError` (and
the live `clear_extra(key)` bug) showed up as `PASS`.

Every suite has a `__main__` runner and none needs pytest (it is not installed
in the AstrBot venv). Run the whole gate with:

```powershell
$py = "D:\AstrBotLauncher-0.1.5.5\AstrBot\venv\Scripts\python.exe"
$p  = "D:\AstrBotLauncher-0.1.5.5\AstrBot\data\plugins\astrbot_plugin_text_voice_lang_split"
Get-ChildItem "$p\tests\test_*.py" | ForEach-Object {
  & $py $_.FullName; "{0} exit={1}" -f $_.Name, $LASTEXITCODE
}
```

A "the fix works" claim needs a **control run**: disable only the new wiring,
keep the helpers, and show the new assertions go red. v1.13.11 did this for the
near-copy rule — with the wiring off, the turn re-emitted `[A, <break>, B]` and
the voice source was A+B = 120 chars, matching the production
`delivered_chars=120` exactly. A green-only run proves nothing about the defect.

Rules for this suite:
- never re-implement `VoiceTool`/`build_description` in a test; import them;
- mock events must mirror the real signatures (`clear_extra(self)` takes no key,
  `set_extra(key, value)`, `get_extra(key=None, default=None)`) — asserted with
  `inspect.signature`;
- `get_audio` is an `AsyncMock` returning a real temp path;
- "a voice was sent" is asserted by counting `context.send_message` awaits, not
  by checking a flag;
- runners end with `raise SystemExit(1 if failed else 0)`, so a failure is never
  silent.

```bash
# Run with AstrBot venv (REAL import layer, full integration):
$py = "D:\AstrBotLauncher-0.1.5.5\AstrBot\venv\Scripts\python.exe"
foreach ($t in @("test_translation_context.py", "test_split_parity.py",
                 "test_translation_prompt.py", "test_phase2.py", "test_smoke.py",
                 "test_split_and_toggle.py", "test_voice_tool.py",
                 "test_filter_text_for_tts.py", "test_strip_thinking.py",
                 "test_benign_error_filter.py", "test_dup_signal.py",
                 "test_redundant_tail.py", "test_stream_two_streams.py",
                 "test_voice_install_order.py")) {
  & $py "tests\$t"
}

# Standalone (no AstrBot deps needed, reference layer only):
python tests/test_translation_context.py
python tests/test_strip_thinking.py
python tests/test_filter_text_for_tts.py
```

`test_translation_prompt.py`, `test_translation_context.py` and
`test_strip_thinking.py` have dual layers: reference layer (standalone) +
integration layer (requires the AstrBot venv). `test_split_parity.py` needs the
plugin's `v1.8.0` git tag and rewrites `tests/_ref_main_v180.py`.

## Commands

```bash
ruff format data/plugins/astrbot_plugin_text_voice_lang_split/
ruff check data/plugins/astrbot_plugin_text_voice_lang_split/
git push origin main
```

Run from AstrBot project root.

## Constraints

- AstrBot >= 4.22.0 (`track_temporary_local_file` introduced here)
- Python 3.10+ (AstrBot baseline)
- No external dependencies
