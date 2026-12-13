- **Local voice input works on current PyAV.** `VoiceInputHandler` handed faster-whisper a file
  path, which its PyAV decoder rejects on PyAV 14+ (`metadata_errors=`); it now hands over
  ffmpeg-decoded samples from navig-audio, and falls back to the path when that is unavailable.
