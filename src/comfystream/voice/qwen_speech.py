"""Qwen3 CustomVoice speech for the realtime runner."""
import asyncio

import numpy as np

from .engines import resample_to_output


class QwenSpeech:
    name = "Qwen3-TTS-12Hz-1.7B-CustomVoice"

    def __init__(self, path: str):
        self.path = path
        self.model = None
        self.lock = asyncio.Lock()

    def load(self):
        import torch
        from qwen_tts import Qwen3TTSModel

        self.model = Qwen3TTSModel.from_pretrained(
            self.path, device_map="cuda:0", dtype=torch.bfloat16, attn_implementation="sdpa"
        )

    def voices(self):
        return ["alloy", "serena"]

    def resolve_voice(self, voice):
        if voice.lower() not in self.voices():
            raise ValueError(f"Unsupported voice: {voice}")
        return "serena"

    async def synthesize(self, text, voice, speed=1.0):
        speaker = self.resolve_voice(voice)
        async with self.lock:
            waves, rate = await asyncio.to_thread(
                self.model.generate_custom_voice, text=text, language="English", speaker=speaker,
                instruct="Speak like a warm, engaged conversational partner. Use natural pauses and a light smile.",
                max_new_tokens=512,
            )
        return resample_to_output(np.asarray(waves[0], dtype=np.float32), int(rate))

