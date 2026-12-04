"""Phase 2 tests: task cancellation (2.1), temp-file lifecycle (2.3),
translation error counter (2.5), concurrency limiting (5.2).

REAL layer (requires AstrBot venv). Run:
& "D:\\AstrBotLauncher-0.1.5.5\\AstrBot\\venv\\Scripts\\python.exe" tests\\test_phase2.py
"""

import asyncio
import os
import sys
import tempfile
from unittest.mock import AsyncMock, MagicMock

sys.path.insert(0, r"D:\AstrBotLauncher-0.1.5.5\AstrBot")
sys.path.insert(0, r"D:\AstrBotLauncher-0.1.5.5\AstrBot\data\plugins")

from astrbot_plugin_text_voice_lang_split import translate, voice_utils  # noqa: E402
from astrbot_plugin_text_voice_lang_split.main import TextVoiceLangSplit  # noqa: E402
from astrbot_plugin_text_voice_lang_split.voice_utils import (  # noqa: E402
    TempFileManager,
    voice_slot,
)

# ── 2.3 TempFileManager ─────────────────────────────────────────────────


def _make_temp_file():
    fd, path = tempfile.mkstemp()
    os.close(fd)
    return path


def test_temp_manager_track_release():
    mgr = TempFileManager()
    path = _make_temp_file()
    mgr.track(path)
    assert path in mgr.tracked()
    mgr.release(path)
    assert not os.path.exists(path), "file must be deleted on release"
    assert path not in mgr.tracked()


def test_temp_manager_release_missing_tolerated():
    mgr = TempFileManager()
    mgr.track(r"Z:\definitely_missing_%s.wav" % os.urandom(4).hex())
    mgr.release(next(iter(mgr.tracked())))  # must not raise


def test_temp_manager_cleanup_all():
    mgr = TempFileManager()
    paths = [_make_temp_file() for _ in range(3)]
    for p in paths:
        mgr.track(p)
    mgr.cleanup_all()
    assert all(not os.path.exists(p) for p in paths)
    assert len(mgr.tracked()) == 0


def test_temp_manager_double_release_safe():
    mgr = TempFileManager()
    path = _make_temp_file()
    mgr.track(path)
    mgr.release(path)
    mgr.release(path)  # second release must be a no-op


# ── 5.2 voice_slot ──────────────────────────────────────────────────────


def test_voice_slot_none_unlimited():
    async def run():
        active = 0
        peak = 0

        async def worker():
            nonlocal active, peak
            async with voice_slot(None):
                active += 1
                peak = max(peak, active)
                await asyncio.sleep(0.03)
                active -= 1

        await asyncio.gather(*[worker() for _ in range(5)])
        return peak

    assert asyncio.run(run()) == 5, "None slot must not limit concurrency"


def test_voice_slot_semaphore_bounds():
    async def run():
        sem = asyncio.Semaphore(2)
        active = 0
        peak = 0

        async def worker():
            nonlocal active, peak
            async with voice_slot(sem):
                active += 1
                peak = max(peak, active)
                await asyncio.sleep(0.03)
                active -= 1

        await asyncio.gather(*[worker() for _ in range(5)])
        return peak

    peak = asyncio.run(run())
    assert peak == 2, f"Semaphore(2) must cap concurrency at 2, got {peak}"


# ── 2.1 _spawn_voice_task / terminate ───────────────────────────────────


def _bare_plugin():
    plugin = TextVoiceLangSplit.__new__(TextVoiceLangSplit)
    plugin._bg_tasks = set()
    plugin._terminated = False
    plugin._streaming_texts = {"s1": "pending"}
    plugin._temp_manager = TempFileManager()
    return plugin


def test_spawn_voice_task_registers():
    plugin = _bare_plugin()

    async def never():
        await asyncio.sleep(3600)

    async def run():
        task = plugin._spawn_voice_task(never())
        assert task in plugin._bg_tasks, "spawned task must be registered"
        return task

    task = asyncio.run(run())
    task.cancel()


def test_terminate_cancels_tasks_and_cleans():
    plugin = _bare_plugin()
    path = _make_temp_file()
    plugin._temp_manager.track(path)

    async def never():
        await asyncio.sleep(3600)

    async def run():
        task = plugin._spawn_voice_task(never())
        await plugin.terminate()
        await asyncio.sleep(0.05)
        return task

    task = asyncio.run(run())
    assert task.cancelled(), "in-flight task must be cancelled by terminate"
    assert not os.path.exists(path), "terminate must clean tracked temp files"
    assert len(plugin._streaming_texts) == 0, "terminate must clear streaming texts"


def test_spawn_refuses_after_terminate():
    plugin = _bare_plugin()
    plugin._terminated = True

    async def never():
        await asyncio.sleep(3600)

    assert plugin._spawn_voice_task(never()) is None, (
        "no new task may be spawned after termination begins"
    )


# ── 2.5 TRANSLATION_ERRORS ──────────────────────────────────────────────


def _config(**overrides):
    base = {
        "voice_language": "Japanese",
        "translate_instructions": "",
        "emotion_intensity": "auto",
        "translate_provider": "",
        "translate_timeout": 30.0,
    }
    base.update(overrides)
    return base


def _event_stub():
    ev = MagicMock()
    ev.get_extra = MagicMock(return_value=None)
    ev.unified_msg_origin = "test:group:1"
    return ev


def test_translation_errors_counter_increments_on_failure():
    before = translate.TRANSLATION_ERRORS
    ctx = MagicMock()
    ctx.get_current_chat_provider_id = AsyncMock(return_value="p")
    ctx.llm_generate = AsyncMock(side_effect=RuntimeError("provider down"))
    result = asyncio.run(translate.translate_text(ctx, _config(), "hello", _event_stub()))
    assert result is None
    assert translate.TRANSLATION_ERRORS == before + 1


def test_translation_errors_counter_unchanged_on_success():
    before = translate.TRANSLATION_ERRORS
    ctx = MagicMock()
    ctx.get_current_chat_provider_id = AsyncMock(return_value="p")
    resp = MagicMock()
    resp.completion_text = "こんにちは"
    ctx.llm_generate = AsyncMock(return_value=resp)
    result = asyncio.run(translate.translate_text(ctx, _config(), "hello", _event_stub()))
    assert result == "こんにちは"
    assert translate.TRANSLATION_ERRORS == before, (
        "success must not increment the error counter"
    )


# ── 5.2 semaphore wiring in __init__ ────────────────────────────────────


def _mock_ctx():
    ctx = MagicMock()
    ctx.add_llm_tools = MagicMock()
    return ctx


def test_init_semaphore_from_config():
    p2 = TextVoiceLangSplit(_mock_ctx(), {"tts_concurrency": 2, "remove_patterns": []})
    assert p2._tts_semaphore is not None
    assert p2._tts_semaphore._value == 2

    p0 = TextVoiceLangSplit(_mock_ctx(), {"tts_concurrency": 0, "remove_patterns": []})
    assert p0._tts_semaphore is None, "0 must mean unlimited (no semaphore)"

    pneg = TextVoiceLangSplit(_mock_ctx(), {"tts_concurrency": -1, "remove_patterns": []})
    assert pneg._tts_semaphore is None, "negative must mean unlimited"

    pdefault = TextVoiceLangSplit(_mock_ctx(), {"remove_patterns": []})
    assert pdefault._tts_semaphore is not None
    assert pdefault._tts_semaphore._value == 2, "default tts_concurrency must be 2"


if __name__ == "__main__":
    print("Testing Phase 2 fixes (REAL layer)")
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
    print(f"\nPhase 2 failures: {failed}")
    raise SystemExit(1 if failed else 0)
