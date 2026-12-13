- **Removed two pieces of code that could never run.** The Telegram autoheal report imported an
  `analyze_error` function that does not exist, so its "Suggested solutions" section never
  appeared; `navig/contextmenu/legacy_tools.py` had no reader left after its entries moved to the
  tool catalog.
