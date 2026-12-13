- **Spoken voice and dictation through the gateway.** `/api/deck/voice/speak` retries another
  voice of the same language on a free engine when one gives no audio (Edge refuses some sentences
  per voice), reporting it in `X-Navig-Voice-Fallback`. `/api/voice/transcribe` keeps the uploaded
  clip's real container (Echo's WebM was saved as `.oga`/`.wav`).
