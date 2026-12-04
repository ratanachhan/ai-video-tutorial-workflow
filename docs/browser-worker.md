# Browser-worker operating guide

This guide is the daily entry point for the existing P7 production pipeline. It does not add a new runtime, change signing policy, or make browser files persistent.

## Activate once

Give GPT Worker the repository URL and the instruction: **Use this repository's AGENTS.md and video-tutorial skill as my production instructions. Restore my active tutorial checkpoint if needed, then continue until my next required decision.**

For a new session, reconnect or clone the authorized repository if necessary, inspect the revision, and read AGENTS.md plus this guide. Use a compatible checkout and the local tools required by README.md. Install missing dependencies when necessary; do not repeat setup, smoke renders or full engineering regressions for every production command. If toolchain or implementation changes invalidate receipts, report the actual scope.

Private project state is authoritative, not chat memory. Use the existing project directory when available; otherwise restore the latest owner-selected complete portable ZIP. Do not initialize a replacement for an existing project. If there are several candidates, show their IDs and titles and ask which to use. Never assume a Library link is accessible or a temporary path is durable.

## Default editorial policy

Load [the natural-screen editorial standard](natural-screen-editorial.md) and `config/editorial-presets/natural-screen.json`. Apply automatically to SKYVVA software tutorials unless the owner overrides it. Treat the preset as worker guidance; use only supported validated stage inputs. Prioritize full interaction context, measured narration, continuous original movement and comfortable chapter transitions. For pacing revisions compare original and current preview motion around every changed cut; keep the private review ledger and stop at affected independent gates.

For a new tutorial, follow the standard's **Accepted cutting workflow: reusable step-by-step procedure (preset v2)**. Use actual spoken chapter onset and wording, trim only redundant silence together with video, review changes in short audiovisual samples and preserve accepted ranges. Optional owner-supplied background music uses a consistent quiet reference-style mix; verify runtime capability, authorization and review binding before mixing. Never assume the old project music is available or licensed for a new use.

## Short commands

| Owner says | Worker behavior |
| --- | --- |
| Create a tutorial from this recording / Follow our saved cutting workflow | Initialize a new project with the supplied source, script and audio; apply the natural-screen preset v2 step by step and continue to the first gate. |
| Continue / Next / Resume | Inspect current status and pending decisions; run eligible stages, stopping at the next genuine gate or blocker. |
| Show status | Run status and report next action, no unnecessary rendering. |
| Review narration | Show the current script review, cue timestamps, evidence and unresolved questions. |
| Revise cue 5 | Record the targeted V2 revision, replace the affected draft and revalidate; obtain fresh independent approval. |
| Improve pacing / fix chapter transitions | Review original vs current motion; restore lost context and revise affected V5/V6 inputs according to the natural-screen policy. |
| Improve zoom / branding | Prepare a V6 editing revision; preserve unaffected narration and audio. |
| Render preview | Continue only through valid prerequisites to V7; stop at V8 for human review. |
| Approve narration / preview | Treat this as review intent; prepare the existing challenge and request an external signature, never fabricate it. |
| Export checkpoint | Export a complete private checkpoint, verify its integrity and expose the actual file. |
| Render final | Verify all required dependencies and approvals, then use the orchestrator's final render operation. |

The worker carries out CLI operations itself. Do not ask the owner to copy commands between assistants or send back machine-readable reports except when required for an external signing or artifact transfer step.

## Execute with the existing CLI

From the repository root, substitute the actual private root and project ID (never the literal placeholders):

```bash
python3 -m pipeline.orchestrator --root "$private_projects" list
workflow=(python3 -m pipeline.orchestrator --root "$private_projects" --project "$project_id")
"${workflow[@]}" status
"${workflow[@]}" context
"${workflow[@]}" continue
"${workflow[@]}" export "$private_checkpoint_zip"
```

For a fresh workspace use `python3 -m pipeline.orchestrator --root "$fresh_private_projects" restore "$private_checkpoint_zip"` and inspect the restored project. Supply the authorized public trust files, reviewer principal and compatible Chromium via the documented global flags before the operation. Use the same trust/configuration for dependent stages. Exit 2 means a blocked stage or decision; inspect and resolve the specific blocker rather than looping. Exit 1 means failure; inspect bounded diagnostics. Exit 0 does not imply final production approval: check the returned state.

For V2, use the skill's bounded evidence and narration procedure, and install the actual validated draft via the orchestrator's input commands. For V6/V7 use the relevant editing and QA guidance. Distinguish observed screen states from inferred actions; sample targeted evidence only within configured limits. Never claim an adapter tooltip's version is the deployed adapter version without separate evidence. Keep application labels exact.

Record owner requirements using the brief or `remember user_instruction` as appropriate; proposals and unresolved questions are separate. Journal notes do not themselves change stage inputs or grant approval. Use the documented input and revision commands for material changes. Preserve supplied opening/closing clips and audio if requested; verify the existing composition can meet that requirement (the P4/P5 narration-only path excludes original source audio by default). Do not claim preservation from the script alone or append unreviewed media after final QA.

## Independent approvals: one-time reviewer setup

The owner independently manages the private signing key and the authorized public allowed-signers file. Never create a key or trust policy on behalf of the owner, upload the private key to the worker, derive trust from a checkpoint, or silently substitute a fixture signer. If no trusted public configuration is available, stop and ask for the human-managed file and authorized principal. The public trust file must be placed outside the repository and managed project root. It may be reused for future projects, subject to the owner's trust policy; it is not itself an approval.

After the owner reviews the current narration, generate the exact V3 challenge with the existing CLI. For example, after setting the actual authorized principal and trust path:

```bash
workflow=(python3 -m pipeline.orchestrator --root "$private_projects" --project "$project_id" --signers "$allowed_signers" --reviewer "$reviewer")
"${workflow[@]}" challenge V3 --principal "$reviewer" > "$challenge"
```

Export the exact challenge bytes for external signing. The owner runs `ssh-keygen -Y sign -f "$reviewer_private_key" -n video-tutorial-script "$challenge"` in their own trusted environment. Import the returned signature with `"${workflow[@]}" input narration.sig --file "$returned_signature"`, then continue using the same authorized trust. The runtime verifies the signature and current artifact binding; do not record PASS before verification. For material timing, edits and preview reviews use the respective V5, V6 and V8 procedures and namespaces from README.md; V8 also requires independently reviewed feedback and `--review-signers`. A revised artifact requires a new applicable approval.

## Voice and rendering limitations

P7 does not issue paid provider requests; it can use imported manual narration or previously verified provider audio. If live TTS is required, present the existing P3 plan and stop for explicit separate spending authorization and supported execution; do not claim that approval alone causes P7 to send provider requests. Do not repeat an ambiguous billable request. Never substitute synthetic tones for real speech. Real audio quality, semantic correspondence and visual review need actual evidence and an authorized reviewer. Keep final dimensions consistent with the approved preview; changes that require review must be approved again.

## Browser persistence and delivery

Use the defaults in `config/production.json` for SKYVVA tutorials. The
standard timeline is 1920 × 1080 at 30 fps, and its review preview uses the
same dimensions. Render the preview from the approved composition and its
media assets. For an existing 720p preview override, change only the V7
height setting and obtain fresh V8 approval. Final production defaults to
H.264 MP4 at CRF 18.

- At each approval gate, meaningful completed stage and session handoff, export the current complete portable ZIP; metadata-only archives cannot resume.
- Verify archive integrity and when necessary test restoration in a fresh private workspace. Restore can invalidate workspace-bound P3 scope and downstream approvals; revalidate rather than promising unchanged approval status.
- Provide actual accessible downloadable artifacts using the available worker artifact mechanism. Report BLOCKED if export cannot be made accessible. A temporary internal path or a chat message saying the file was saved is not proof of durable delivery.
- Never commit private source, audio, video, project checkpoints, reviewer trust, logs or credentials to GitHub. Source-code fixes follow the separate engineering delivery process.
- Do not claim automation runs after the session ends. The owner can resume using a complete checkpoint and the compatible source revision.

## Response format

Keep everyday responses short: **Stage/status; completed work; downloadable artifacts; pending decision; next action.** Include relevant usage and costs when observed, or state unavailable. No routine implementation prompt, repeated roadmap, or mandatory paste-back into a separate chat. Ask only for input genuinely necessary to proceed. Stop when an independent signature, spending decision, unresolved evidence, unsupported operation or budget limit requires human action.
