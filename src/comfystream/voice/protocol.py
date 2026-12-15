"""Names and limits of the voice agent's wire protocol.

The session validator (``agent``), the HTTP runner (``server.voice_runner``) and
the OpenAPI document (``comfystream.openapi.voice``) all read them here, so the
document can't promise what the runner refuses. Standard library only.
"""

from __future__ import annotations

MODALITIES = ("audio", "text")
TRANSPORTS = ("webrtc", "websocket")
AUDIO_FORMATS = ("pcm16",)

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

# Conversation items a client adds.
MESSAGE_ROLES = ("user", "assistant", "system")
CLIENT_TEXT_PARTS = ("input_text", "text")
MAX_ITEM_ID_CHARS = 64

# Transports and the single-use client secret.
EVENTS_CHANNEL = "oai-events"
SECRET_QUERY = "client_secret"
# OpenAI's browser WebSocket clients pass the key as a subprotocol.
WS_SECRET_PROTOCOL = "openai-insecure-api-key."
WS_PROTOCOL = "realtime"
MAX_SDP_BYTES = 64 * 1024
# One event per frame; 4 MiB of base64 holds about 65 s of 24 kHz PCM16 in one append.
MAX_WS_MESSAGE_BYTES = 4 * 1024 * 1024
