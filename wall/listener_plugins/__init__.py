"""Listener plugins (spec 4.4): Mira's Pi listener, one small plugin per part. `specs()` is the explicit list the
core and `mira check` read; the order here is the tie-break order of the plugins' `order` fields."""

from mirakit.plugin import PluginSpec


def specs() -> list[PluginSpec]:
    from . import (agc_mic, brain_fast, brain_hermes, control_http, gate_wake, intent_calendar, intent_music, intent_printers,
                   intent_school, intent_screens, intent_time, intent_weather, loop_turns, mute_zero, persona_file,
                   playback_miraaudio, reporter_agentos, reporter_level, source_pipewire, source_wav, speech_link, stt_remote,
                   tts_remote, vad_silero, wake_kws, intent_attention, attention_queue, intent_timers,
                   intent_camera, usefulness_runtime, kev_shadow, intent_system)
    return [m.SPEC for m in (
        loop_turns, source_pipewire, source_wav, mute_zero, agc_mic, wake_kws, vad_silero, speech_link, stt_remote,
        tts_remote, gate_wake, intent_music, intent_time, intent_weather, intent_school, intent_calendar, intent_printers,
        intent_screens, brain_hermes, brain_fast, persona_file, playback_miraaudio, reporter_agentos,
        reporter_level, control_http, intent_attention, attention_queue, intent_timers, intent_camera,
        usefulness_runtime, kev_shadow, intent_system)]
