"""Benchmark-matched Nano FP32 adapter. Sentence pipelining, not token streaming."""
from pathlib import Path
import threading
from .base import pcm_chunks


class ChatterboxNanoProvider:
    identity = "chatterbox-nano-fp32"

    def __init__(self, root="/home/aiserver/tts-mira"):
        self.root = Path(root)
        self.model = None
        self._active = {}
        self._lock = threading.Lock()

    def load(self):
        import torch
        from chatterbox.tts_turbo import ChatterboxTurboTTS
        torch.set_num_threads(4)
        # Exact loading and conditioning calls from bench-aiserver.py.
        self.model = ChatterboxTurboTTS.from_pretrained(device="cuda", nano=True)
        self.model.prepare_conditionals(str(self.root / "downloads/voice-male/marius.wav"))
        if self.model.sr != 24000:
            self.unload()
            raise ValueError("unexpected model sample rate")
        with torch.inference_mode():
            self.model.generate("Hello. I am ready to help.")

    def unload(self):
        self.model = None
        import gc
        gc.collect()
        import torch
        torch.cuda.empty_cache()  # only this process's unused allocator blocks

    def health(self):
        return {"ready": self.model is not None, "provider": self.identity}

    def cancel(self, utterance_id):
        with self._lock:
            event = self._active.get(utterance_id)
            if event:
                event.set()

    def stream(self, request, cancel_event):
        if self.model is None:
            raise RuntimeError("provider not ready")
        import numpy as np
        import torch
        from listener_plugins.speaking import split_sentences
        with self._lock:
            self._active[request.request_id] = cancel_event
        try:
            # Existing listener segmentation handles abbreviations/decimals.
            for sentence in split_sentences(request.text):
                if cancel_event.is_set():
                    return
                with torch.inference_mode():
                    samples = self.model.generate(sentence).detach().cpu().numpy().reshape(-1)
                pcm = (np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes()
                for chunk in pcm_chunks(pcm, self.identity, request):
                    if cancel_event.is_set():
                        return
                    yield chunk
        finally:
            with self._lock:
                self._active.pop(request.request_id, None)

    synthesize_stream = stream
