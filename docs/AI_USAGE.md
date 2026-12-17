# AI usage

| Tool | Used for |
|---|---|
| Claude Code (Anthropic) | Planning, code, tests and documentation |
| Antigravity CLI with Gemini (Google) | Reviews of the design before the event |

The builder writes these modules by hand. AI tools may write their tests and review them, but not the code:

- `src/twice/oracle.py`
- `src/twice/turnstile.py`
- `app/worker/claims.py`

None of the three exists yet. This file is updated when they do.
