# P3 voice production

Verify the active signed P2 review with the locally managed trust file. Use the deterministic `pipeline.voice_production` CLI and prepare a voice plan before generating or importing audio. Fixtures are for synthetic tones only. They cannot authorize spoken narration or paid operations.

Use the exact approved text. Check the configured voice, pronunciation settings, cache hits, request limits and provider-specific pricing before seeking paid authorization. The human operator must independently authorize the specific plan, pricing ceiling and expiry with a separate signature. Never provide or sign either approval on their behalf. Keep credentials in the environment and out of prompts, logs, config and artifacts. Send only the approved text and voice settings on an authorized provider request. No evidence media is sent.

For manual narration, use one reviewed local recording per segment. Check normalized audio measurements, report overlong segments, and preserve the original audio or response. After an interruption, reuse validated cache entries or resume local processing of a saved response. A request with an unknown outcome requires operator reconciliation before attempting any replacement. Treat its actual cost as unknown.

Report synthetic tones separately from narration. Production readiness requires genuine reviewed evidence, signed narration approval and valid spoken audio. Timing alignment belongs to P4.
