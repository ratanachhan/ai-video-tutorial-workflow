# AI Video Tutorial Workflow

Local-first Codex + Remotion production of narrated software demonstrations.

## Setup
Requires Node.js 22+, npm, Python 3.10+, FFmpeg/FFprobe and Codex CLI.
Run `npm ci`, then install the official agent skills with `npx --no-install remotion skills add` from this repository. The custom `video-tutorial` skill is included.
Run `npm audit`, `npm run typecheck`, `python3 -m unittest discover -s tests`, and `npm run render:smoke` for the P0 checks. Use `npm run studio` to open the composition in Studio.

The initial composition is a smoke-test canvas, not a production tutorial. P0 defines contracts; P1-P8 implement production. No paid calls are performed by this foundation.

## Workflow
Place private source media in public/projects/<id>/ and working artifacts in projects/<id>/; both are ignored by Git. Keep credentials in environment variables. Start Codex in the repository and request $video-tutorial. See docs/roadmap.md and config/stages.json.

For an existing local scaffold, back up your work and clone this repository into a separate folder; do not force-push over it.
