"""Names and limits of the voice agent's wire protocol.

The session validator (``settings``), the conversation (``agent``), the HTTP runner
(``server.voice_runner``) and the OpenAPI document (``comfystream.openapi.voice``) all
read them here, so the document can't promise what the runner refuses. Standard library
only. Names follow OpenAI's Realtime API; ``beta`` holds the names of its retired beta.
"""

from __future__ import annotations

TRANSPORTS = ("webrtc", "websocket")
# A reply is spoken or written. Speech always comes with its transcript.
OUTPUT_MODALITIES = ("audio", "text")
# WebSocket audio formats and their sample rates. All mono.
AUDIO_FORMATS = {"audio/pcm": 24000, "audio/pcmu": 8000, "audio/pcma": 8000}

# Session settings. Ranges are inclusive (low, high).
TOOL_CHOICES = ("auto", "none", "required")
MAX_INSTRUCTIONS_CHARS = 16000
MAX_TOOLS = 64
TOOL_NAME_PATTERN = r"[A-Za-z0-9_-]{1,64}"
LANGUAGE_PATTERN = r"[a-z]{2,3}"
TEMPERATURE_RANGE = (0.0, 2.0)
SPEED_RANGE = (0.25, 4.0)
MAX_OUTPUT_TOKENS_RANGE = (1, 32768)
VAD_THRESHOLD_RANGE = (0.0, 1.0)
VAD_PREFIX_PADDING_MS_RANGE = (0, 2000)
VAD_SILENCE_DURATION_MS_RANGE = (0, 5000)
# Turns end on silence, never on meaning, so ``semantic_vad`` is served as how long a
# silence its ``eagerness`` waits for.
SEMANTIC_VAD_SILENCE_MS = {"low": 1200, "medium": 800, "high": 400, "auto": 800}

# Conversation items a client adds. The text part each role writes.
MESSAGE_TEXT_PARTS = {"user": "input_text", "assistant": "output_text", "system": "input_text"}
MAX_ITEM_ID_CHARS = 64

# Replies asked for with ``response.create``.
CONVERSATIONS = ("auto", "none")
MAX_METADATA_PAIRS = 16
MAX_METADATA_KEY_CHARS = 64
MAX_METADATA_VALUE_CHARS = 512
MAX_INPUT_ITEMS = 256
# Replies outside the conversation that may run at once.
MAX_SIDE_RESPONSES = 4

# Transports and the single-use client secret.
EVENTS_CHANNEL = "oai-events"
SECRET_QUERY = "client_secret"
# OpenAI's browser WebSocket clients pass the key as a subprotocol.
WS_SECRET_PROTOCOL = "openai-insecure-api-key."
WS_PROTOCOL = "realtime"
# What a client may ask a secret to last; the runner's own limit can be shorter.
SECRET_TTL_RANGE = (10, 7200)
MAX_SDP_BYTES = 64 * 1024
# One event per frame, as large as livepeer-builder's relay passes: about 4 minutes of
# 24 kHz PCM16 as base64.
MAX_WS_MESSAGE_BYTES = 16 * 1024 * 1024
