const routes = {
  "ace-music": [
    "POST /v1/music/generations"
  ],
  "birefnet": [
    "POST /v1/image-transformations"
  ],
  "flux-image": [
    "POST /v1/images/generations"
  ],
  "triposr": [
    "POST /v1/meshes/generations"
  ],
  "voice-agent": [
    "GET /healthz",
    "GET /realtime",
    "POST /realtime",
    "POST /realtime/client_secrets",
    "DELETE /realtime/{session_id}",
    "POST /session",
    "GET /status"
  ],
  "whisper": [
    "POST /v1/audio/transcriptions"
  ]
};
