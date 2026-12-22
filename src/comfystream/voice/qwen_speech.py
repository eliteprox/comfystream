"""Qwen3 CustomVoice speech for the realtime runner."""
import asyncio

import numpy as np

from .engines import KOKORO_VOICES, resample_to_output

SPEAKER = "serena"


class QwenSpeech:
    name = "Qwen3-TTS-12Hz-1.7B-CustomVoice"

    def __init__(self, path: str, device: str = "cuda:0"):
        self.path = path
        self.device = device
        self.model = None
        self.lock = asyncio.Lock()

    def load(self):
        import torch
        from qwen_tts import Qwen3TTSModel

        self.model = Qwen3TTSModel.from_pretrained(
            self.path, device_map=self.device, dtype=torch.bfloat16, attn_implementation="sdpa"
        )

    def voices(self):
        # One speaker. It answers to OpenAI's voice names so that a client's default works.
        return sorted({*KOKORO_VOICES, SPEAKER})

    def resolve_voice(self, voice):
        if voice.lower() not in self.voices():
            raise ValueError(f"Unsupported voice: {voice}")
        return SPEAKER

    async def synthesize(self, text, voice, speed=1.0):
        speaker = self.resolve_voice(voice)
        async with self.lock:
            waves, rate = await asyncio.to_thread(
                self.model.generate_custom_voice, text=text, language="English", speaker=speaker,
                instruct="Speak like a warm, engaged conversational partner. Use natural pauses and a light smile.",
                max_new_tokens=512,
            )
        return resample_to_output(np.asarray(waves[0], dtype=np.float32), int(rate))

