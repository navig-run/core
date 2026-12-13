- **Prompt caching works for Claude models reached through OpenRouter.** The caching check only
  knew `claude-sonnet-4-5`, not `openrouter:anthropic/claude-sonnet-4.5`, and the OpenRouter route
  never sent the cache marker, so every turn re-paid the full system prompt and tool definitions.
