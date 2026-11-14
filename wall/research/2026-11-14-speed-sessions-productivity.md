# Mira research and measurements, 2026-11-14

Three Haiku web researchers (only pages they opened are cited) plus measurements on the real machines.

## Measured on the machines
- Pi listener log (Nov 13 to 14): heard-to-reply text 7 s for "See you soon" (trivial), 19 s for a printer question,
  27 s for "pull up my AI Robo Arm project", and "bring up the Roblox character video question" timed out at 35 s.
  TTS first audio adds 1.1 to 2.3 s after the text.
- Root cause: Hermes's Claude provider (`claude-subscription-directsdk-experimental`, model claude-haiku-5-5[1m]) spawns a
  fresh Claude CLI process on the Pi 4 for every model call (`directsdk.py` Popen per request), often 2+ calls a question.
- Warm `claude -p --input-format stream-json` on the Mac mini (subscription, model haiku, own 1-line system prompt, no
  tools): first token 2.03 s, 1.28 s, 0.54 s on turns 1 to 3; process start about 4.9 s (so keep a warm spare).
- Sessions: `~/.claude/sessions/<pid>.json` on each Mac holds the app's session title (`name`), `bridgeSessionId`,
  status and a local messaging socket. A headless `claude -p` with SendMessage sees only same-machine sessions; a Remote
  Control session sees every RC session on every Mac (ListAgents, list_sessions, list_events, send_message).
- Answer-back test (throwaway RC session asking an AskUserQuestion): a sent message does not answer a pending dialog, it
  queues. `interrupt_session` aborts the dialog (and drops queued messages), then a sent message is taken as the answer,
  but the session labels it "peer session message, not owner" and will not treat it as Arya's approval without a rule.

## Report 1: latency (target under 2 s to first audio)
1. Call the model directly and keep it warm; drop per-call CLI spawns on the voice path. Anthropic's latency cookbook
   measures Haiku 5.5 TTFT about 0.5 s (17k prompt) and 0.76 s (100k). https://platform.claude.com/cookbook/latency-optimization-latency-optimization
2. One model call per question: prefetch the context the question always needs instead of tool round trips (same source).
3. Answer simple intents locally, escalate only hard ones (same source; keep thinking on for hard questions).
4. Static prefix plus prompt caching, small tool list (same source: cached turn 1.7 s to 0.5 s on a long prompt).
5. Pre-rendered filler or earcon if the model is late (Inworld example timeout 1200 ms; AWS loudness-matched clips).
   https://docs.inworld.ai/realtime/usage/responsiveness , https://builder.aws.com/content/3KREFKYYAEJuEwaL5XiDMgG1ann/killing-dead-air-how-we-made-a-phone-agent-sound-like-it-is-listening
6. Shorter endpointing (fixed 500 ms silence is the biggest controllable gap; semantic end of turn 150 to 200 ms).
   https://www.softcery.com/lab/voice-agent-latency-budget-microphone-to-speaker
7. Start the model on stable STT partials (saves 200 to 600 ms, wastes some calls). Same source.
8. Streaming STT (sherpa-onnx streaming zipformer) so text is ready when speech ends; benchmark on the mini first.
   https://k2-fsa.github.io/sherpa/onnx/pretrained_models/online-transducer/zipformer-transducer-models.html
Budget: capture 40, endpoint 200, final STT 250, model first token 600, filler 0 to 50, TTS first audio 300, hops 150 ms.

## Report 2: steering many coding sessions away from the keyboard
- Claude Code hooks (Stop, Notification with permission_prompt and idle_prompt, StopFailure) are the base of every
  notify setup. https://code.claude.com/docs/en/hooks
- Remote Control: outbound only, push "when actions required", forwarded dialogs can expire (dialogExpiry).
  https://code.claude.com/docs/en/remote-control
- Closest architecture to Mira: a voice assistant that reads each tmux pane, queues decisions and routes spoken replies
  back. https://hyperdev.matsuoka.com/p/the-conversation . Also claude-squad (tmux plus worktree per agent).
- Practices: cap parallel agents by review capacity (3 to 5), worktree per agent, spec before delegating, split "needs you"
  from FYI alerts, batch check-ins, re-ask stale questions. Willison: https://simonwillison.net/2025/Oct/5/parallel-coding-agents/
- Spoken summary spec (used by mira-brain): count first, needs-you items with the question in under 15 words, blocked,
  working with age, finished; under 20 s; never read code. Answer flow: read back with the session name, send only on
  "send", report success only after the session shows a new event.

## Report 3: what people automate with home voice and wall displays
1. Every action as a described tool that returns success or error text (Home Assistant LLM scripts).
   https://www.home-assistant.io/voice_control/exposing_scripts_to_llms/
2. Native commands first, LLM as fallback (timers, stop, music stay local). https://www.home-assistant.io/blog/2025/09/11/ai-in-home-assistant
3. Follow-up list capture ("add milk", "add rice") into one list context: fits the school to-do.
4. Panel-aware plain-language edits on a Pi wall hub with Claude ("move soccer to 4 pm"). https://andrew1431.github.io/family-hub/
5. Assistant-initiated questions from sensors ("print finished, clear the bed?"), with a confirm before any printer action.
6. Scheduled briefs without a chat (already have the morning brief).
7. Appliance-style kiosk hygiene (HDMI off at night, read-only SD or RAM disk). https://www.hanselman.com/blog/HowToBuildAWallMountedFamilyCalendarAndDashboardWithARaspberryPiAndCheapMonitor.aspx
Pitfalls: LLM timers and multi-device commands are the weakest part of Alexa+-style assistants; gadgets that were not
better than a phone died (Rabbit, Humane, https://www.slashgear.com/2026417/worst-ai-devices-ever-made-users-say );
build for daily tasks, not demos.
