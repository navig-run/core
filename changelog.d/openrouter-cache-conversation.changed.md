- **On the OpenRouter route a tool loop's conversation is cached too.** A second cache marker now
  sits on the newest message, so each turn reads everything before it from cache, not only the
  system prompt and tool definitions.
