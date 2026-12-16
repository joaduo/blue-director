"""bluedirector.voice.streaming — the ``WS /stream`` pipeline.

The continuous-transcription half of the shared STT service, split
out of ``stt_server.py`` by responsibility:

- ``config`` — ``STREAM_FIELDS``/``StreamConfig``, the live-tunable
  stream settings snapshot each connection takes;
- ``vad_backend`` — real silero construction (probability tap +
  injected-fake seam), per-connection state;
- ``segmenter`` — VAD window segmentation: fixed-size windows,
  preroll, utterance open/close, max-length cap, the stream-relative
  sample clock;
- ``worker`` — transcription scheduling: one worker thread, FIFO
  finals, latest-wins partials, cross-utterance prompt chaining;
- ``annotations`` — the per-segment ``annotations`` block (word
  times, VAD confidence, pauses, RMS, wps, language/question/speaker);
- ``session`` — ``StreamSession``, the small orchestrator tying the
  collaborators together;
- ``transport`` — the websocket plumbing: codec selection, PCM/Opus
  decode into the bounded intake queue, ready/error/close handling,
  thread shutdown.
"""
