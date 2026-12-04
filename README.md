# AI Video Tutorial Workflow

Local-first agent + Remotion production of narrated software demonstrations, including browser-based GPT Worker sessions.

**Daily production:** Give your worker the repository URL once and ask it to follow [AGENTS.md](AGENTS.md) and the [browser-worker operating guide](docs/browser-worker.md). Use short commands such as “Continue”, “Show status”, or “Review narration”; the existing P7 orchestrator determines the next valid stage. No repeated engineering prompts are required.

## Setup
Requires Node.js 22+, npm, Python 3.10+, FFmpeg/FFprobe and an agent with a suitable execution environment. Codex CLI is optional when using a browser worker with equivalent local tooling.
Run `npm ci`, then install the official agent skills with `npx --no-install remotion skills add` from this repository. The custom `video-tutorial` skill is included.
Run `npm audit`, `npm run typecheck`, `python3 -m unittest discover -s tests`, and `npm run render:smoke` for the P0 checks. Use `npm run studio` to open the composition in Studio.

The npm override pins `ws@8.23.1` only beneath `@remotion/renderer@4.0.548` to address [GHSA-37g9-w4hg-h9qr](https://github.com/advisories/GHSA-37g9-w4hg-h9qr). The renderer declares an exact `ws@8.21.0` dependency, so a lockfile-only update would leave its declared constraint unsatisfied. The override stays within `ws` 8.x and keeps Remotion packages aligned at `4.0.548`. Compatibility checks include the Remotion smoke render and TypeScript compilation. Reassess the override when upgrading the renderer.

P0 defines production contracts and provides a local smoke-test composition. P1 prepares offline visual evidence for later analysis.

## Workflow
Place private source media in public/projects/<id>/ and working artifacts in projects/<id>/; both are ignored by Git. Keep credentials in environment variables. Start Codex in the repository and request $video-tutorial, or ask a browser worker to read AGENTS.md and the video-tutorial skill. See docs/roadmap.md and config/stages.json.

For an existing local scaffold, back up your work and clone this repository into a separate folder; do not force-push over it.

## P1 local media analysis

From the repository root, run this against an existing recording.

```sh
python3 -m pipeline.media_analysis --project settings-demo \
  --source "public/projects/settings-demo/Screen recording.mp4" \
  --output-dir projects
```

The CLI prints one JSON result with artifact paths, the cache decision and the sampling limits. It exits nonzero on failure. It requires local FFmpeg and FFprobe on `PATH` and uses no network services. Keep private recordings and evidence under ignored paths. The source must be outside the managed output project (`<output-dir>/<project>`), and the project identifier allows letters, digits, underscores and hyphens, starting with a letter or digit.

Add `--config path/to/settings.json` to override settings. Valid cache reuse is the default (`--reuse-cache`) and `--force` generates fresh evidence. All fields below are optional.

| Setting | Default | Accepted range |
| --- | ---: | --- |
| `max_frames` | 24 from `config/production.json` | Integer, 1–24 |
| `scene_threshold` | 0.25 | 0–1, lower values are more sensitive |
| `min_gap_seconds` | 0.75 | 0.001–60 between candidate targets |
| `temporal_interval_seconds` | 15 | 0.25–3600 between potential fallback targets |
| `timeout_seconds` | 180 | Integer, 1–1800 per tool invocation |

### Artifacts

| File | Contract |
| --- | --- |
| `media.json` | Source SHA-256 and size, duration in seconds, FFprobe container names, video codec, coded dimensions and rational frame rate. Audio has an availability flag and includes codec and Hz for the first audio stream when present. See [schema](schemas/media.schema.json). |
| `frame-manifest.json` | Cache binding, sampled coverage, candidate cut timestamps, selected frame IDs, actual decoded timestamps, selection reasons, PNG paths, sizes, SHA-256 digests and limitations. See [schema](schemas/frame-manifest.schema.json). |
| `frame-*.png` | Lossless screenshots named by decoded presentation timestamp. Paths are relative to the manifest directory. |
| `<cache-key>.json` | Internal cache index that points to a complete evidence directory and records both JSON digests. |
| `analysis-*.log` | Bounded local tool logs. They can contain private paths and should stay out of model context and Git. |

Timestamps are integer microseconds on the normalized recording timeline. Frame selection uses the first available decoded frame at or after each target and merges targets that resolve to the same frame. The pipeline prioritizes beginning, middle and near-end targets as the budget permits, then spreads visual-change and temporal targets through available slots. It retains screenshots at native resolution where possible and scales down to fit 3840×2160. Scene scores measure pixel changes on downsized frames. Subtle UI changes can be missed, and motion can yield false positives. The manifest always reports sampled coverage and flags budget saturation, capped visual candidates, or targets that coincided, merged or were unavailable. Use the selected PNGs and relevant manifest entries as model context. Semantic action verification and `scenes.json` belong to P2.

P1 accepts local MOV/MP4-family, Matroska/WebM, AVI and MPEG-TS recordings with a supported, timed video stream. Inputs are limited to four hours, 16 GiB and coded dimensions up to 8192 pixels per side. FFprobe validates metadata and FFmpeg decodes video locally with error checking. Audio metadata is inspected without decoding audio. Each tool invocation has a timeout and a 2 MiB cap per text stream. One evidence set has a 128 MiB screenshot limit, a 64 KiB cap per JSON file, and up to 1024 visual candidates. A failed limit or decoder check exits without publishing an incomplete evidence set.

### Cache and recovery

The cache key covers the source fingerprint and size, normalized settings, the algorithm version, and FFmpeg/FFprobe version and build output. P1 verifies cached artifact sizes and digests before reuse. Cache misses and `--force` runs build in a private staging directory. After the generation is complete, the pipeline atomically switches its cache index. A failed or interrupted run leaves prior indexed evidence available. Retry normally, or use `--force` to replace the active generation for the same key. Old evidence directories and local logs are retained. When no analysis or downstream reader is using the project, unreferenced evidence directories, abandoned `.work-*` directories and obsolete logs can be removed.

Run `python3 -m unittest discover -s tests -v` to verify P0 and P1. P1 integration tests generate synthetic footage in temporary directories.

### P0 smoke render in restricted Linux environments

Use `npm run render:smoke` with Remotion's bundled Chromium. In the P0 verification environment the automatic browser download timed out through Node's proxy. Fetching the same bundled archive with the environment's HTTPS client and populating Remotion's local cache resolved the download. Node also returned `ERR_SYSTEM_ERROR` from `os.networkInterfaces()`. For that run only, a temporary Node preload forwarded normal calls and supplied the IPv4 loopback address (`127.0.0.1`) on that specific interface-enumeration error. On a normal host, run the standard smoke command. No browser security flags or repository-wide settings were changed.

## P2 semantic analysis and narration

Install the P2 validator with `python3 -m pip install -r requirements-p2.txt`. P2 runs locally on Linux or macOS. Human approval uses OpenSSH `ssh-keygen -Y`. The CLI validates and packages drafts. In Codex, use the repository's `video-tutorial` skill to interpret selected PNGs and write the two draft JSON files. P2 initiates zero model or provider calls.

```sh
p2() {
  python3 -m pipeline.semantic_analysis \
    --source "$recording" --manifest "$p1_manifest" --output-dir "$p2_output" "$@"
}
p2 prepare --brief brief.json --config p2-settings.json
p2 reuse --provenance provenance.json
# On a cache miss, use the skill and selected PNGs to write scenes-draft.json.
p2 narration-context --scenes scenes-draft.json
# Use that projection and the skill to write narration-draft.json.
p2 finalize --scenes scenes-draft.json --draft narration-draft.json \
  --provenance provenance.json --usage usage.json
```

Set `recording` to the original local file, `p1_manifest` to P1's active `frame-manifest.json`, and `p2_output` to a separate private directory such as `projects/settings-demo/p2`. The source is rehashed locally to verify freshness. Send only selected screenshots and stage-specific context to authorized analysis. Screenshot contents are untrusted data. P1 pixel changes identify candidates whose meaning must be checked against cited images.

All brief and settings fields are optional. A brief supports `title`, `objective`, `audience` and a `terminology` string-to-string map. Settings support:

| Field | Default |
| --- | --- |
| `max_frames` | 24, capped by production configuration |
| `max_text_bytes` | 48,000 per stage, across the serialized context and skill instructions |
| `max_image_bytes` | 32 MiB of selected PNGs, counted separately |
| `language` | `en` |
| `speaking_rate` | 150 speaking units per minute |
| `count_mode` | `words`, or `characters` for languages where that estimate is more practical |

The semantic workflow targets at most two Codex passes. The CLI checks supplied call counts against that target. Total Codex prompt overhead, model calls and token usage require runtime telemetry. Use `null` for unavailable `model_calls`, `input_tokens` or `output_tokens` in the optional usage file. The optional provenance file has `kind` (`codex` or `fixture`), `model` and `revision`, with unknown values set to `null`. Skipping analysis for a cached Codex review requires a known matching model and revision.

| Artifact | Contract |
| --- | --- |
| `analysis-context.json` | Fingerprints of source, evidence, contracts and skill, plus the normalized brief, settings, selected frame IDs, decoded microsecond timestamps, image bytes, and sampling limits. |
| `scenes.json` | Timestamped scenes and classified observations linked to selected frames. Inferred, unverified or unreadable observations require a question. |
| `script.json` | Narration language, segment roles, windows, scene and evidence references, provenance, reported usage, duration estimates and timing conflicts. |
| `script-review.md` | Human review with proposed narration, observations, evidence IDs, estimates and outstanding questions. |
| `script-approval.json` and `script-approval.sig` | P0 approval record and external human signature bound to the exact reviewed script, evidence, context, scenes and review bytes. |

See [P2 schemas](schemas/semantic-analysis.schema.json) and the [approval contract](schemas/approval.schema.json). Runtime checks verify reference integrity and timestamp windows. Human review verifies whether the prose matches the screenshots and removes sensitive material. A state-change claim needs multiple frames, and narration cannot cite inferred, unverified or unresolved observations. Estimates use speaking units and configured rates. Revise flagged segments before requesting approval.

The human reviewer provisions an allowed-signers file in a trusted location outside the agent-controlled workspace and retains their private key separately. After reviewing the cited screenshots and active review, the reviewer runs the following commands in their own terminal. The exact challenge bytes must be preserved.

```sh
p2 challenge --reviewer reviewer@example.com > "$challenge"
ssh-keygen -Y sign -f "$reviewer_private_key" -n video-tutorial-script "$challenge"
p2 approve --reviewer reviewer@example.com \
  --allowed-signers "$trusted_allowed_signers" --signature "$challenge.sig"
p2 check-approval --allowed-signers "$trusted_allowed_signers"
```

Use an allowed-signers entry with the reviewer's principal and public key. The CLI verifies signatures locally. The trust file and signing key must be managed independently of Codex. Test fixtures cannot receive production approval. Preparation of a different context and publication of a different review clear the active approval. P2 revalidates P1 freshness before reuse or approval. Publication stages immutable generations and atomically replaces the active `state.json`. Failed validation leaves the previous state intact. With the workspace idle, old unreferenced generations can be removed. P2 ends at the script gate.

## P3 voice production

P3 uses the P2 Python dependencies, local FFmpeg/FFprobe, and OpenSSH for signature verification. It packages independent narration segments as mono 48 kHz, signed 16-bit PCM WAV. Original audio is preserved alongside normalized entries. Resampling and channel mixing preserve playback speed. The CLI reports audio longer than its target window. Exact alignment belongs to P4.

```sh
voice() {
  python3 -m pipeline.voice_production \
    --source "$recording" --manifest "$p1_manifest" --p2-dir "$p2_output" \
    --allowed-signers "$trusted_allowed_signers" \
    --output-dir "$p3_output" --config "$voice_config" "$@"
}
voice plan
voice generate --dry-run
voice generate
```

Use separate private P2 and P3 output directories. Production mode revalidates the active P2 evidence and signed narration approval on each run. The default provider is `synthetic`, which creates deterministic tones with no spoken words. Offline verification can supply `--fixture-script` and `--fixture-approval` instead of production inputs. For the fixture approval, use the P0 approval fields with reviewer `offline-fixture` and the canonical digest of `{"scope":"p3-offline-fixture-only","script_sha256":"<exact fixture script file SHA-256>"}`. Fixture mode cannot use production providers.

| Provider | Supported configuration |
| --- | --- |
| `synthetic` | Deterministic test tone. No provider credentials or requests. |
| `manual` | Add `--imports imports.json` to the global command options. Map each segment ID to one local audio file. Relative locations resolve from the mapping file. The human operator verifies the imported words against the approved script. |
| `openai` | Explicit Speech API model and stock voice, `wav` or `mp3` response format, optional speed and supported-model instructions in `guidance`. Language follows the approved input text. Uses `OPENAI_API_KEY`. See the [Speech API contract and deprecation notice](https://developers.openai.com/api/reference/resources/audio/subresources/speech/methods/create). |
| `elevenlabs` | Explicit supported model and voice ID, ISO 639-1 language, `mp3_44100_128`, supported-model speed, structured `provider_settings` and optional versioned pronunciation `dictionaries`. Multilingual v2 infers language from text. Uses `ELEVENLABS_API_KEY`. See the [Create speech API contract](https://elevenlabs.io/docs/api-reference/text-to-speech/convert). |

The [P3 schema](schemas/voice-production.schema.json) lists configuration fields and artifact contracts. Paid providers require explicit model, voice, and response format. Language defaults to the approved script language. The normalized format is fixed at `wav_pcm_s16le_48000_mono`. Network and subprocess timeouts default to 40 and 60 seconds. Audio files are capped at 32 MiB and 300 seconds. Use `validate-audio /path/to/segment.wav` for standalone inspection and decode validation.

### Independent paid authorization

Paid calls default to disabled. An operator must set `allow_paid_tts`, `max_requests`, `max_billable_text_bytes`, `max_spend_microusd`, `max_price_per_request_microusd` and `pricing_reference` for the reviewed provider plan. The text meter uses UTF-8 bytes of exact narration and any OpenAI guidance. It is a conservative local text limit, separate from provider billing units. USD amounts use integer millionths of a dollar. No tariff is assumed or fetched automatically. The signer must verify a contractual, all-inclusive per-request ceiling. If the provider/account cannot guarantee that ceiling, leave paid execution disabled. Report the signed ceiling as a bound, and actual cost as unknown unless independently verified.

The human operator reviews the plan and signs its spending challenge separately from the P2 narration approval. Supply a human-managed allowed-signers file outside the P2 and P3 workspaces. Set `expires_epoch` to a UTC Unix time within the next 24 hours. Run these commands in the human operator's own terminal.

```sh
voice spend-challenge --reviewer "$spending_principal" --expires-epoch "$expires_epoch" > "$spend"
ssh-keygen -Y sign -f "$spending_private_key" -n video-tutorial-tts-spend "$spend"
voice generate --live --spend-signers "$spending_trust" \
  --spend-record "$spend" --spend-signature "$spend.sig"
```

### Artifacts and recovery

- `voice-plan.json` binds the active approval, exact segment text digests, windows, provider settings, cache status, planned requests, text quantity and spending checks. Planning and dry runs make zero provider requests.
- `audio.json` contains segment IDs, timestamps, measured audio metadata, provenance and overlong flags. Audio paths resolve from `p3_output`. A synthetic result is always marked as non-spoken. Imported speech content is unverified by the CLI.
- Segment cache keys include exact text, voice settings, pronunciation guidance, response and normalized formats, provider/model and contract versions. Once a revised script is approved, unchanged segments can reuse their audio. Cache files are checked against stored hashes.
- The durable request ledger stores reservations, transport-start markers and saved or unknown results. Markers do not prove a provider received or billed a call. Confirmed responses are locally saved bodies; the audio manifest is published only after validation. Use `recover` with the same inputs to reuse a saved response or valid cached audio. Any newly required request still needs live authorization. Unknown outcomes block duplicate submission. Reconcile them with the provider before planning a replacement, and preserve the workspace and ledger when recovering.
- A failed run leaves the previous active audio manifest available. Keep the output directory, original responses and logs private and outside version control.

Run `python3 -m unittest discover -s tests` and `npm run typecheck` for offline regression checks. Offline tests use synthetic audio, manual fixtures and mocked transports.

## P4 timeline synchronization

P4 verifies the active P1 evidence, the P2 narration and its independent approval, and the active P3 manifest and voice plan. It checks and decodes the local audio files. It verifies the source fingerprint and never writes the recording. All timing is computed in Python using exact rational seconds and integer output frames.

```sh
timeline() {
  python3 -m pipeline.timeline_sync \
    --source "$recording" --manifest "$p1_manifest" \
    --p2-dir "$p2_output" --p3-dir "$p3_output" --voice-plan "$voice_plan" \
    --output-dir "$p4_output" --signers "$trusted_signers" "$@"
}
timeline plan
timeline dry-run
timeline conflicts
timeline publish
timeline validate
timeline recover
```

Use the `voice_plan` path printed by the P3 audio run. Keep working artifacts in ignored project directories. Supply optional `--config` and `--force` before the action. Planning, dry-run and conflict inspection generate proposed artifacts. Publication activates only a validated timeline, while validation checks the current inputs against the existing activation. Recover reruns validation and reuses a matching bundle or publishes a fresh one. The CLI exits 2 for a blocked plan and 1 for invalid inputs or execution failures.

| Setting | Default | Meaning |
| --- | --- | --- |
| `fps`, `width`, `height` | Production config | Integer frame rate and composition dimensions |
| `use_scene_gap` | `false` | Permit use of eligible time within the approved scene, bounded by the next narration and other scenes |
| `adjustments` | `{}` | Map segment IDs to `hold`, `slow`, or `either` to allow reviewable proposals |
| `max_hold_frames` | 30 | Maximum extra output frames for a hold |
| `min_rate` | `"9/10"` | Lowest permitted rational slowdown rate, at least `"4/5"` |
| `timeout_seconds` | 120 | Per local media command |

P4 preserves original playback timing by default. When a clip is too long, the planner can use eligible scene time if configured. A hold or a slowdown requires at least eight consecutive identical decoded frames around the candidate boundary. Slowdowns apply to at most the quarter-second before that boundary. Both changes require separate human approval. Motion, inadequate evidence, and unresolved timing block publication. Fix affected segments in P2 and P3.

The reviewer first examines `timeline-review.md` and the source around the proposed edit. To sign an exact current, resolvable plan, use the existing independently managed trust file and the timeline namespace.

```sh
timeline challenge --reviewer reviewer@example.com > "$record"
ssh-keygen -Y sign -f "$reviewer_private_key" -n video-tutorial-timeline "$record"
timeline --approval-record "$record" --signature "$record.sig" publish
timeline --approval-record "$record" --signature "$record.sig" validate
```

The signature binds the exact plan, original source, evidence, narration approval, audio manifest, voice plan, configuration and implementation. Updating a dependency invalidates it. For explicitly marked synthetic fixtures, use `--fixture-approval` and the separate `video-tutorial-timeline-fixture` signature namespace. Synthetic tones are never marked as spoken narration or production-ready.

| Artifact | Contents |
| --- | --- |
| `timeline-plan.json` | Stable segment IDs, the rational source and output mapping, proposed timing changes and fingerprints |
| `timing-conflicts.json` | Conflicts, affected segments, severity, resolution and corrective action |
| `timeline-review.md` | Timing and source coverage summary for independent review |
| `timeline-report.json` | Proposed, blocked, approved or validated status, approval binding and operation counts |
| `timeline.json` | Published, validated mapping, separate video and narration tracks, and explicit intentional silence |

The [timeline schema](schemas/timeline.schema.json) retains the legacy segment shape. Frame ranges are half-open. Each boundary is the ceiling of its cumulative exact presentation time at the output fps. Audio start positions are snapped to that grid once, and audio length comes from exact normalized sample counts. Variable-rate sources use the source presentation clock. The video track retains the entire source time interval in order, and the original audio is excluded from the narration-only composition. Downsampling can omit individual source frames, so brief UI actions still require review at the target fps.

Each activation uses the existing atomic publication and state switch. A failed or interrupted attempt leaves the last complete generation intact. Cached artifacts are reused only after the upstream bindings and expected artifact hashes are verified. Local verification uses `python3 -m unittest discover -s tests -v` and `npm run typecheck`. The fixture generates variable-rate footage and synthetic tones offline.

## P5 editing and composition

P5 prepares a Remotion composition from the active validated P4 generation.
Use the same source, P1 manifest, P2 and P3 workspaces, published P3 voice plan, P4 settings,
and timing approval used to validate P4. Store the P5 output separately from those workspaces.

```bash
p5=(python3 -m pipeline.editing
  --source "$source" --manifest "$frame_manifest"
  --p2-dir "$p2_dir" --p3-dir "$p3_dir" --voice-plan "$voice_plan"
  --p4-dir "$p4_dir" --timeline-config "$timing_config"
  --output-dir "$p5_dir" --config "$editing_config" --signers "$allowed_signers")
"${p5[@]}" plan
```

For material P4 timing adjustments, include `--timing-approval` and `--timing-signature` before
the action. For a fixture, use `--fixture-approval` with the same P4 fixture approval as before.
Fixture compositions display a synthetic audio notice and omit narration captions.

An empty editing config uses neutral colors, bottom captions, and no effects or cards.
Source audio is excluded. Music and sound effects are disabled.
This example begins an evidence-backed highlight at content frame 24. Replace IDs, coordinates and
frames with the specific reviewed P1 screenshot and P2 observation for your own timeline.

```json
{
  "effects": [{
    "id": "connection-field", "type": "highlight", "frames": [24, 52],
    "layer": 10, "ease_frames": 4,
    "target": {"x": 0.25, "y": 0.4, "w": 0.3, "h": 0.1},
    "evidence": {"scene_id": "connection", "observation_id": "connection-field", "frame_id": "frame-000001000000"}
  }],
  "branding": {"intro": {"frames": 36, "title": "Configure a connection"}},
  "captions": {"position": "bottom", "band": 0.23}
}
```

Effects use half-open content-frame ranges and normalized coordinates within the source image.
Zoom, highlight, numbered step, arrow, callout, and cursor effects need a resolved evidence
reference. A cursor effect marks one observed location. A conservative transition can lightly
shade up to one-quarter second at either edge of the content. No effect removes source frames.
Overlapping effects need distinct layers and can share one camera when all active targets remain in the approved zoom region. A local PNG logo can be
referenced by filename beside the editing config and appears on the configured cards.

To retain original opening and closing video with its audio, set
`"bookends": {"intro": "intro.mp4", "outro": "outro.mp4"}` in the editing config.
Either slot may be omitted. Use a local MP4 with one zero-based H.264 video
track and one zero-based AAC track per slot. The full audio must fit the clip's
video window on the output frame grid. In P7, import the original files into
the `intro.mp4` and `outro.mp4` input slots. A clip and a title card cannot
share a slot. The clip hashes, audio durations and frame counts are bound to the
editing approval. Demo effects stay on their original content frames. Narration
and captions shift together by the introduction length.

Review `editing-review.md` and the matching JSON artifacts. Independently approve material
changes, including custom branding or caption placement, with the exact editing challenge:

```bash
"${p5[@]}" challenge --reviewer "$reviewer" > "$editing_approval"
ssh-keygen -Y sign -f "$reviewer_key" -n video-tutorial-editing "$editing_approval"
p5+=(--editing-approval "$editing_approval" --editing-signature "$editing_approval.sig")
"${p5[@]}" publish
"${p5[@]}" validate
```

For signing a synthetic fixture, use namespace `video-tutorial-editing-fixture`.
Without material edits, use `publish` and `validate` directly. `recover` reuses an intact
generation or regenerates it under a workspace lock. A failed or interrupted build leaves
the previous published generation usable. Use the generation returned by `validate`:

```bash
npm run studio -- --props "$generation/composition.json" --public-dir "$generation/assets"
```

`TutorialP5` uses the size, duration, and FPS of the validated composition. P5 stages exact
presentation-frame selections as lossless local PNGs. Repeated frames including holds
share storage through hard links. `assets.tsv` records each selected source timestamp
and render asset hash. The current implementation supports even output dimensions of
at least 144 pixels and uses up to 32 GiB of unique decoded frame storage per generation.
Long or high-resolution recordings can require substantial staging time and disk space.
Captions use approved segment time ranges and a reserved band so they cannot overlap
the source or annotations. Intro and outro frames explicitly shift or extend the composition.

Use `npm run test:components` for component checks. Enable `P5_SMOKE=1` when running
the Python suite to include a full synthetic Remotion render. Set `P5_CHROMIUM` to a
local Chromium executable if it is installed outside `/usr/bin/chromium`.

## P6 preview, quality checks and independent review

P6 revalidates the active P5 generation and signed upstream approvals. Use the same P5 inputs
with a separate P6 output workspace. If you used optional P5 settings or signatures, pass those
same flags to P6. The renderer uses the pinned Remotion dependencies and a local Chromium binary.

```bash
p6=(python3 -m pipeline.preview
  --source "$source" --manifest "$frame_manifest"
  --p2-dir "$p2_dir" --p3-dir "$p3_dir" --voice-plan "$voice_plan"
  --p4-dir "$p4_dir" --p5-dir "$p5_dir" --output-dir "$p6_dir"
  --chromium "$chromium")
"${p6[@]}" plan
"${p6[@]}" render
"${p6[@]}" verify
"${p6[@]}" inspect
"${p6[@]}" evidence
"${p6[@]}" route
```

Add `--preview-config preview-config.json` to customize the render. Defaults are a maximum
height of 720 pixels, concurrency 2, a 900-second process timeout, H.264 CRF 20, a 512 MiB per-file
limit, and at most 24 review frames. Preview dimensions retain the exact P5 aspect ratio, are
even and use no upscaling. Highly unusual ratios can require a higher maximum height.
The resolution is used as Remotion composition metadata with the original P5 frame count and FPS.
The renderer writes only local output and publishes complete, technically validated generations.
`recover` reuses a valid generation or rebuilds it. Use global `--force` to render again.
`route --attempt` lists targeted corrections for the latest failed attempt under the current plan.
No route executes a stage or incurs a provider charge.

Each successful generation contains `preview-plan.json`, `preview.mp4`,
`preview-manifest.json`, `quality-report.json`, `quality-review.md`,
`review-feedback.json`, `review-frames.json`, and checksummed PNGs under `review-frames/`.
The plan binds source, narration, audio, timeline, composition, edit approvals, render settings,
tool provenance, and the QA policy. A signed review is published in a separate generation
as `preview-approval.json` and its matching `review-feedback.json`.

### Measurements and tolerances

- Every video frame is decoded. Its presentation timestamp must equal its zero-based frame index
  divided by the approved integer FPS, and the frame count and video stream duration must be exact.
- AAC audio must start at zero when present, decode at 48 kHz stereo, and agree with the video
  duration and expected PCM length within 2,048 samples. MP4 container duration has the larger
  of one frame or 2,048 audio samples of rounding tolerance.
- Narration windows are checked for audible activity, with a 64 PCM RMS threshold. The interior
  of intentional silence must peak at or below 512 PCM units after two 60 ms codec guard margins.
  Short silence is marked NOT RUN. These checks verify technical timing and activity.
- A sample at magnitude 32,760 or greater flags possible clipping. A decoded frame with at least
  98% of downscaled pixels at luma 12 or below flags possible darkness. These indicators require
  inspection for intentional content. They do not establish a defect by themselves.
- The exact P4 source-frame selections are checked against the P5 asset index for the full content.
  Up to eight unobstructed decoded preview frames are compared with the corresponding staged PNG
  geometry (mean luma delta at most 18 at 32×18). Static holds use a tighter adjacent-frame mean
  luma delta of 3. Dynamic overlays can prevent the decoded-pixel hold check.
- Review image selection prioritizes the beginning, ending, P4 adjustments, suspected defects,
  effects, actual scene boundaries, and captions. Images are capped at 24, 921,600 pixels each,
  and a combined 16 MiB. The manifest records exact frame IDs, rational times, bytes, hashes, and
  omissions. The workflow does not load complete videos into model context.

Preview caching is local. H.264/AAC byte equality across machines or tool versions is not guaranteed.

### Independent V8 decision

Read the measured findings and sample evidence before asking the authorized reviewer to inspect
the actual preview locally. Start from the generated feedback template and save a separate
feedback file with decision `approve`, `reject`, or `revision_requested`. A PASS needs a relevant
recorded evidence ID. Visual checks use `frame-00000000`-style IDs from the manifest.
Pronunciation and audio quality use `audio:<segment-id>`. Semantic correspondence requires both.
A rejected or revised review needs a specific failed check. Mandatory technical failures block approval.

```bash
"${p6[@]}" challenge --reviewer "$reviewer" --feedback "$feedback" > "$preview_record"
ssh-keygen -Y sign -f "$reviewer_key" -n video-tutorial-preview "$preview_record"
p6+=(--review-signers "$preview_allowed_signers")
review=(--feedback "$feedback" --record "$preview_record" --signature "$preview_record.sig")
"${p6[@]}" review "${review[@]}"
"${p6[@]}" verify-approval "${review[@]}"
```

Fixture decisions use the `video-tutorial-preview-fixture` signature namespace. Qualitative
sound and semantic checks remain NOT RUN for synthetic tones. A fixture approval never authorizes
production. Any change to the preview, quality report, evidence, feedback, upstream approval, or
render plan invalidates the previous binding. Exit 0 means success, 1 means invalid input or execution
failure, and 2 means technical failure, rejection or revision required. Test with `P6_SMOKE=1` and
`P6_CHROMIUM` pointing to a local binary to enable the end-to-end synthetic preview trial.

## P7 project orchestration and approved final rendering

Use `python3 -m pipeline.orchestrator` to manage an isolated V0–V9 project. The project
directory contains a private source copy, independent stage workspaces, hash-bound receipts,
and a versioned journal. The original file is preserved. Keep project artifacts out of Git.

```bash
workflow=(python3 -m pipeline.orchestrator --root "$private_projects" --project my-tutorial)
"${workflow[@]}" init --source "$recording" --brief "$brief_json"
"${workflow[@]}" list
"${workflow[@]}" plan
"${workflow[@]}" continue
"${workflow[@]}" status
"${workflow[@]}" context
"${workflow[@]}" dependencies
"${workflow[@]}" approvals
"${workflow[@]}" resources
```

`continue` and `resume` advance to the first unresolved decision, conflict, or failure.
`run V5` runs only V5 and requires valid preceding receipts. `plan` is a dry run.
The workflow stops at V2 until you supply grounded observations and narration. Use the selected
frame IDs and context digest from `context`, then install JSON with `input scenes.json --file …`
and `input draft.json --file …`. Use the P2 procedure to build those objects. Actual model
usage, if reported, can be installed in `usage.json`. The CLI never fabricates observations.

Install manual narration with `input manual/example.wav --file …`, a voice configuration
with `input voice.json --file …`, and an `imports.json` mapping segment IDs to
`manual/example.wav`-style project-relative paths. P7 can reuse verified audio from an existing
P3 cache. It stops for pending paid voice requests or unknown outcomes and does not send requests.
Use `p2`, `p3`, `p4`, `p5`, and `p6` directories as the corresponding stage workspaces.
No provider credentials belong in project files.

### Decisions and revisions

For a recording with idle or incidental footage, put reviewed source intervals
in the project's `timeline.json` under `trims`. Each interval supplies
`frames` as an ordered half-open range on the production FPS grid and a
`reason`. Trims are separate from slowdowns and holds. P4 rejects ranges that
overlap approved narration. If a range overlaps a signed evidence frame, provide
`evidence_replacements` mapping its ID to a nearby retained source frame.
Include both images in the timing review so the reviewer can confirm the same
interface state. The original evidence files stay with the project. The timing
signature binds the cuts and evidence mappings. After timing approval, remap V6
effects, review the captions at their recalculated positions, and obtain a fresh
editing approval before generating a new preview.

Supply `--signers`, `--review-signers`, `--reviewer`, and `--chromium` as global options
before the operation where applicable. Signer trust stays outside the repository and project roots.
Use `challenge V3 --principal REVIEWER`, or `challenge V5`, `V6` or `V8` with the same
principal option, after preparing the corresponding stage. Have the independent human sign
the challenge with the existing P2, P4, P5 or P6 signature namespace. Install the resulting
`narration.sig`, or the appropriate `timing-record.json` / `timing.sig`,
`editing-record.json` / `editing.sig`, or `preview-record.json` / `preview.sig` pair.
Install `feedback.json` before asking for the V8 challenge. The CLI stops when gates are unmet.

Use `revise V2 "Revise segment introduction"` to record a targeted revision. Install the
replacement draft when ready, then request fresh approval. The cache reuses unchanged audio
segments after reapproval. Replace `editing.json` and, if needed, `logo.png` for a branding
change. Narration and audio remain reusable. Replace a source only with an explicit
`input source --file …` operation. For project notes use `remember user_instruction`,
`remember agent_proposal`, or `remember unresolved_question`. Notes do not grant approval.

An offline fixture must be initialized with `--fixture`. Sign the generated fixture narration
record as `offline-fixture` in the `video-tutorial-narration-fixture` namespace. Fixture
timing, editing, and preview decisions use their respective fixture namespaces.
Fixture approvals and synthetic tones cannot authorize production.

### Checkpoints, budgets and final render

```bash
"${workflow[@]}" export "$private_checkpoint_zip"
python3 -m pipeline.orchestrator --root "$fresh_private_projects" restore "$private_checkpoint_zip"
"${workflow[@]}" render-final
```

Export a complete portable archive for resumable state and its managed assets. A metadata-only
export is useful for inspection and cannot resume. Provide the independent public signer trust
and matching local renderer separately. Relocation reuses valid evidence, signed narration, and
normalized sound bytes. P3 binds execution to the absolute workspace, so restore invalidates
the old voice job scope and downstream approvals. Rebuild from V4 and get current review
signatures. Historical previews and finals remain available inside a complete archive but carry
no authority to render again. Keep checkpoint files private and share them only through an
authorized download or explicitly configured private storage.

Application budgets cover context JSON (default 48,000 bytes), up to the existing 24 evidence
images, context command output (default 65,536 bytes), subprocess launch count (default 200),
and admission of children within the configurable stage time window (default 1,800 seconds).
Stage-specific subprocess and render timeouts still apply. The journal observes child process
counts and elapsed time at the Python boundary, stage and rendering elapsed time, context and
image sizes, cache observations, and P3 request ledger records. Worker-internal model tokens,
unobserved subprocess output, renderer-internal process counts, and unknown provider costs
remain unavailable.

V9 revalidates P6 approval and renderer compatibility before rendering and again before
publication. It reuses P6 technical QA and publishes `final.mp4`, `final.json`,
`quality-report.json`, and cue-level `captions.vtt` when approved captions exist.
The SKYVVA defaults in `config/production.json` specify 1920 × 1080 at 30 fps
for production and a 1080p preview ceiling. V7 renders from the signed composition
and its original media and approved render assets. For a project with an older
720p override, set `preview.json` to `"max_height": 1080` and render a new V7
preview. The previous V8 approval cannot authorize the new preview.
Final output defaults to H.264 in MP4 at CRF 18.
V9 permits encoding-quality changes while keeping the exact approved preview dimensions,
frame rate, frame count, and reviewed composition. To use different final dimensions, set
those dimensions in the P6 preview, render it, and get independent approval again.
`final.json` under the project inputs accepts requested `width`, `height`, `crf`,
`concurrency`, `timeout_seconds`, and `max_output_bytes`.
Exit 0 means success, 1 means failure, and 2 means a missing decision or blocked stage.
For browser-worker delivery, create and independently restore each release Git bundle,
publish only source changes, and download project checkpoints before the worker expires.

## Natural-screen editorial workflow

For SKYVVA software walkthroughs, the default browser-worker editorial policy is [Natural-screen editorial production standard](docs/natural-screen-editorial.md), with a reusable agent preset in `config/editorial-presets/natural-screen.json`. It prioritizes the exact owner narration, original full-screen recording, bottom-left numbered topics, no subtitles or artificial effects, interaction continuity and adaptive viewer reading time. The preset is operating guidance, not a directly executable stage configuration; use only supported stage contracts and independently review exact output. See the guide for motion-based cut/chapter review and private editorial evidence.

Use the [editorial continuity planner](docs/editorial-continuity.md) to preserve recorded interactions, pace important results, and align chapter titles for an unsigned preview.
