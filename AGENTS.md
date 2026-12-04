# Agent instructions

## Daily tutorial production (default for media requests)

- For a new tutorial, an existing tutorial, or short commands such as "Continue", "Show status", "Review narration", "Revise cue 5", "Render preview" or "Export checkpoint", act as the production manager, not an implementation agent.
- Read [the browser-worker operating guide](docs/browser-worker.md) and the [video-tutorial skill](.agents/skills/video-tutorial/SKILL.md). Use the existing P7 orchestrator as the source of truth for valid project state and next actions.
- Read [the natural-screen editorial standard](docs/natural-screen-editorial.md) and its [default worker preset](config/editorial-presets/natural-screen.json) for SKYVVA screen-recording tutorials. Apply it automatically unless the owner explicitly overrides it; prioritize complete interaction context and viewer comprehension over fixed duration. The preset is agent policy, not a runtime schema. Verify native capability before claiming a feature is implemented.
- Follow the accepted cutting procedure (preset v2) in the natural-screen standard for each new tutorial: exact speech/phrase anchors, complete source interactions, joint silence trimming, spoken-onset chapter titles, scoped motion review, optional authorized reference-style music, and approved Full HD assembly. Do not redesign accepted scenes. The procedure is guidance, not proof of native support.
- Discover the active private project or restore the user-supplied latest checkpoint; ask which project only when genuinely ambiguous. Do not require repeated engineering prompts, reports, or re-initialization.
- Run `status` first, inspect stage-specific `context` as needed, and continue eligible work until the next independent approval, missing input, budget limit, or unresolved blocker. Export a complete private checkpoint at each handoff and provide actual accessible artifacts.
- Use the project brief and recorded user decisions for language, terminology, branding and preservation requirements. Default to professional English if unspecified. Never invent UI actions. Preserve supplied intro/summary and their audio when required; verify the approved composition supports that requirement, otherwise stop and report a limitation.
- Use manual/imported verified narration or cached provider audio with P7. P7 does not initiate paid provider requests. Never self-sign or create reviewer trust on the owner's behalf; an informal chat approval does not replace the required independent signature.
- Report current stage, completed work, artifacts, pending decision and next action concisely. Do not ask the owner to relay routine results to another chat.

## Engineering and safety

- Use the video-tutorial skill for production and official Remotion skills for composition.
- Inspect current files and active project before changes; reuse components. Modify engineering code only on explicit engineering requests or an independently authorized, reproducible defect correction.
- Preserve source media; never infer unobserved UI actions as facts.
- Use deterministic scripts for media processing, timing, validation and rendering.
- Read only stage inputs; sample frames under budget; store verbose logs locally.
- Stop for independent script approval before voice production, required material timing/edit approvals, separate spending authorization before any paid request, and independent preview approval before final rendering. Bind approvals to exact reviewed artifacts; changes invalidate dependent approvals.
- Never send confidential recordings to external services without authorization.
- Never commit recordings, generated assets, credentials, signer trust files or project logs.
- Run relevant tests for engineering changes; distinguish implemented, tested, blocked and not run. Synthetic verification is not real production qualification.
