# Roadmap
P0: repository, skill, contracts, smoke composition and offline contract tests.
P1: FFprobe and bounded frame sampling.
P2: verified scene observations and narration approval.
P3: authorized TTS and content-addressed caching.
P4: measured audio duration and timeline constraints.
P5: reusable Remotion components and captions.
P6: preview, validation and digest-bound human approval.
P7: resumable orchestration, dependency invalidation, budget enforcement and audit.
P8: real 60-second tutorial with end-to-end evidence.

P0 does not enforce production gates at runtime; these are contracts for later implementation. Suggested initial budgets per analysis pass: 24 frames, 2 model calls, 48000 prompt bytes; refine only with explicit user authorization. No private media uploads by default.
