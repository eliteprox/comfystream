"""Realtime voice agent: WebRTC audio in, speech-to-text, LLM, text-to-speech out.

The wire protocol follows the OpenAI Realtime WebRTC shape (ephemeral session,
SDP offer/answer over HTTP, JSON events on the ``oai-events`` data channel) so
browser clients written for that API work against the ComfyStream runner.
"""
