- **Formations: an agent can name its Claude Code model.** `navig formation sync` writes a
  `model:` line when an agent's `agent.json` has `flags.claude_model` (or `claude_model`):
  `sonnet`, `haiku`, `opus`, `fable`, `inherit` or a full model id. Without it a rendered
  subagent runs on the session's model. A value that is not a model is left out.
