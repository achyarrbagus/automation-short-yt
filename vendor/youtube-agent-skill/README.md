Vendored from https://github.com/jakeschincariol/youtube-agent-skill at
commit a2feb2104981a375ffd4f87ee04f4f5344ac43c6. The skills are included under
the MIT license in this directory. The production workflow explicitly invokes
the relevant skills and uses the others only when their inputs are available.

Local changes: the skills are agent-neutral so Claude Code, Codex and other
Agent Skills clients can use them. The voice profile lives at
`~/.agents/youtube/voice.md` (falling back to `~/.claude/youtube/voice.md`),
and cross-references name skills instead of Claude slash commands. Each skill
is symlinked into `.agents/skills/` (Codex) and `.claude/skills/` (Claude Code)
at the project root.
