# Natural-screen editorial production standard

This is the default worker editorial policy for SKYVVA software walkthroughs unless the owner explicitly overrides it in a private project brief. Load `config/editorial-presets/natural-screen.json` at project activation. It is an **agent operating preset**, not a JSON file to pass directly to the existing P4 or P5 CLI. Map preferences to supported stage inputs; never claim unsupported runtime features are implemented. Do not reinitialize an existing project or replace owner decisions.

## Narration and scope

- The owner's exact supplied script and actual approved narration are authoritative. Preserve every spoken sentence, topic order, explanatory note, filename, version and closing statement. Headings are chapter labels unless they are spoken in the supplied audio. Record an explicit sentence-to-audio/action coverage map; flag unsupported claims or ambiguous actions rather than inventing evidence.
- Prefer the actual owner-supplied Clipchamp Ava Multilingual (English US) audio when requested. Preserve its rate, voice and wording; verify duration from the file, not a guessed words-per-minute estimate. Do not substitute Kokoro or attempt to clone Ava. If audio is absent, stop for the owner-supplied WAV or separately accepted free local voice. Cache and reuse audio only when exact script, source and settings match. Zero paid operations by default.
- The 176-second narration in the first minor-upgrade trial was a project input, **not** a permanent length limit. Let meaningful visual actions and measured speech determine the demonstration duration. Original introduction and summary are separate; preserve their video/audio and duration unless the owner approves an explicit change. Never append unreviewed clips after the preview gate.

## Interaction-driven continuity

Plan complete interaction groups, not one freeze per sentence or click. Each group identifies the observed starting UI, the actual cursor/navigation and interaction, response/loading state, resulting screen and required explanation. Keep enough lead-in and lead-out for viewers to recognize the context. Match action words to actual interactions and result words to actual results; a still screenshot alone cannot establish a click or complete sequence. Do not confuse deployed adapter version/status with a connection tooltip version.

For every proposed cut, compare **original motion immediately before, throughout and after the removed range**, and the resulting join. Preserve the full path through menus, file selection, upload, save, deploy, Monitor and reconfiguration where applicable; never fabricate a missing action or replace it with an unrelated screen. Restore any source context removed by earlier trims that is needed to understand the next step. Remove OBS, redundant waiting and genuinely irrelevant footage only when the interaction remains comprehensible. Do not equate silence, low frame difference or a loading screen with unnecessary content. Review source and preview locally in bounded short windows; do not send private media externally.

Prefer original-speed continuous footage. If narration is longer than a visual group, first restore relevant footage and reading time; then use evidence-grounded controlled slowdown over meaningful motion or a selective hold on a stable, relevant result only when necessary. Avoid mechanically alternating a rapid action with a freeze. Never speed up narration, skip a critical action or squeeze the demonstration into a fixed length. If the actual speech cannot align with essential actions, add a natural pause between speech cues without altering spoken audio, or report the conflict and propose a reviewed timing revision. Do not silently combine trims and holds using a runtime that rejects them.

Viewing-time guidance (not hard thresholds, additive waits, or mandatory freezes):

| Interaction | Suggested time |
|---|---|
| Simple click | 0.5–1 s |
| Menu or dropdown choice | 1–2 s |
| New screen arrival | 1–2 s after arrival |
| Important result/configuration detail | 3–5 s or as long as its explanation needs |
| Topic change | 2–3 s where needed, ideally original continuous motion |

At each topic boundary finish the previous action and result explanation, preserve the actual navigation, show the next relevant screen in a readable state, then introduce the next title at the grounded chapter boundary. The narration introducing navigation may begin before arrival; result narration must not lead the result. Never insert decorative screen wipes or cut before the viewer can understand the prior state.

## Visual style

1920×1080, 16:9, 30 FPS, H.264 MP4, final CRF 18. Render from original validated media, not an upscaled preview. Preserve the entire original recorded screen and aspect ratio; use contain fit if necessary rather than stretch/crop. No zoom, pan, artificial highlights, arrows, circles, cursor animations, added pointer effects, subtitles or reserved caption band. Keep original cursor motion.

Use only the numbered chapter titles from the owner's script in a compact bottom-left lower-third with consistent typography, roughly 2.5% safe margins and a restrained 0.2-second fade where readable. Do not cover UI controls or results; choose a reviewed shorter title visibility window if the bottom-left is occupied. No full-width caption bar. Chapter labels are not spoken subtitles. Keep the original opening and closing unchanged unless specifically approved.

## Stage changes and review evidence

- V2/V3: retain exact owner script; record all sentences, action evidence and uncertainties. Do not shorten text to fit footage. A changed script or unverified evidence requires the existing approval process.
- V4: import the exact approved audio; segment at verified utterance boundaries without changing content/rate; record checksums and measured sample durations. Do not regenerate valid voice audio simply because edit timing changed.
- V5: use actual measured audio, complete interaction groups and source-to-output mapping. Revisit earlier cuts as needed; preserve protected evidence. Review each cut and timing change with the corresponding before/after source windows and resulting preview window. The current trim engine accepts cuts outside approved narration windows and rejects combined trim/slow/hold tracks; do not bypass those restrictions. If a required edit is unsupported, record a reproducible blocker and seek/implement a tested reusable extension under the repository engineering policy.
- V6: bind chapter windows and all visual choices to the exact current timeline. Confirm full screen geometry, no captions/band or extra overlays, and preservation of original bookends. Inspect current renderer/schema before selecting settings; on the initial policy publication, native caption-disable and bottom-left chapters were not in main. Do not edit production assets after approval.
- V7: render full HD and validate actual output. Technical QA is necessary, not sufficient. Provide bounded motion samples across **every** chapter boundary and material cut, plus representative complex actions; use short source/preview clips or explicit timestamps for human local review. Sample frames alone cannot establish natural movement or spoken synchronization. If the budget cannot cover all boundaries, mark unreviewed ranges NOT RUN and block editorial approval until covered.
- V8: request independent review of complete motion and speech, then use the existing signed approval mechanism. Do not fabricate PASS for human review or present a technical pass as editorial acceptance. V9 uses the same approved composition/dimensions and revalidates output.

Keep a private editorial review ledger bound to the script/audio/source, timing and composition digests and exact preview hash. For each sentence record text/ID, measured audio span, source interaction/result span, mapped output span and evidence/uncertainty. For each cut record source removed span, retained lead-in/out, reason, adjacent source/preview windows and protected actions retained. For each chapter record title, previous result, navigation, arriving state, title window and preview timestamps. For each added hold/slow interval record why natural footage was insufficient and its duration. Mark each review PASS/FAIL/NOT RUN with evidence; no approval if an essential action is missing, narration is ahead/behind its intended state, a cut loses context, or any required review is NOT RUN. Keep artifacts private, not Git. This ledger is a worker review requirement, not an automatic semantic validator.

## Daily commands

For “Continue”, “Improve pacing”, “Fix chapter transitions”, or “Use natural-screen preset”, read the active private project and status, apply the above policy, compare current preview to original media, and revise only the affected stage. Preserve all unaffected approvals, narration and assets when their bindings remain valid. Report the precise invalidation scope and issue fresh applicable challenges. Export a portable checkpoint at each gate. No repeated setup or giant prompts. Stop at genuine blockers and independent decisions.
