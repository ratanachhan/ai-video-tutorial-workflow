---
name: video-tutorial
description: Plan or produce narrated software tutorials from existing screen recordings using FFmpeg, TTS and Remotion.
---
# Video tutorial
Read config/stages.json and docs/roadmap.md. Load only active stage artifacts.
V0: inspect source metadata and hash; preserve source.
V1: sample frames, record timestamped observations and uncertainty.
V2: draft narration with time windows based on observed actions.
V3: ask for human approval of exact script digest.
V4: after approval and explicit cost authorization, generate per-segment audio; cache by provider, model, voice, text and settings.
V5: measure actual durations; resolve timing conflicts without changing meaning.
V6: compose with Remotion, preserving UI legibility.
V7: render preview and validate; request human review.
V8: record human approval of exact preview and composition inputs.
V9: render approved composition and validate output.
Use checkpoints and invalidate downstream stages on input changes. Never self-approve.
If a stage implementation is absent, report NOT_IMPLEMENTED and follow the roadmap; do not fabricate outputs.
