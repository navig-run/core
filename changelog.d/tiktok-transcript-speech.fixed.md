- **A TikTok transcript reads the speech again, in the creator's language.** 📝 Transcript showed
  only the on-screen text: every speech-to-text provider failed (the Whisper API key out of
  credits, the local fallback broken by PyAV — fixed in navig-audio 0.6.1) and the failure was
  silent. Speech is now auto-detected instead of pinned to the output-language setting, which
  had garbled English clips for a Russian-reading operator.
