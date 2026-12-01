# Roadmap
P0: repository, skill, contracts, smoke composition and offline contract tests.
P1: implemented local FFprobe inspection, FFmpeg visual change detection, bounded timestamped PNG extraction, and verified evidence caching. See the README for the CLI and artifact contracts.
P2: verified scene observations and narration approval.
P3: authorized TTS and content-addressed caching.
P4: measured audio duration and timeline constraints.
P5: reusable Remotion components and captions.
P6: preview, validation and digest-bound human approval.
P7: resumable orchestration, dependency invalidation, budget enforcement and audit.
P8: real 60-second tutorial with end-to-end evidence.

P0 defines the approval gates for later production stages. P1 enforces up to 24 screenshots per pass and makes zero external provider calls. Semantic scene observations and narration approval begin in P2. The model-call and prompt-byte budgets in production configuration apply to future stages.
