import io
import sys
from pathlib import Path
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from vision.models import VisionConfig
from vision.broker import CameraBroker
from brain.vision_client import FakeVisionProvider


class Clock:
    def __init__(self):
        self.now = 1800000000.0

    def __call__(self):
        return self.now


def jpeg(width=32, height=24):
    from PIL import Image
    out = io.BytesIO()
    Image.new('RGB', (width, height), (100, 140, 120)).save(out, format='JPEG')
    return out.getvalue()


class FakeCapture:
    def __init__(self):
        self.present, self.calls, self.cancelled = True, 0, 0
        self.hook = None
        self.data = jpeg()

    def available(self):
        return self.present

    def capture(self, cancel, max_bytes):
        self.calls += 1
        if self.hook:
            self.hook()
        return self.data

    def cancel(self):
        self.cancelled += 1


@pytest.fixture
def setup_broker(tmp_path):
    made = []
    def factory(**overrides):
        clock = Clock()
        backend = FakeCapture()
        seen = []
        def indicator(state, generation, lease):
            seen.append((state, generation, backend.calls))
            return True
        cfg = VisionConfig(**{'enabled': True, 'cloud_enabled': True, 'retention_verified': True,
                             'consent_policy_version': 'owner-2026-12-18', 'provider': 'anthropic',
                             'provider_model': 'configured-test-model', 'capture_mode': {'width': 32, 'height': 24, 'fourcc': 'MJPG'},
                             'device_by_id': '/dev/v4l/by-id/synthetic-camera', 'state_file': str(tmp_path / f'meta{len(made)}' / 'counts.sqlite'), **overrides})
        broker = CameraBroker(cfg, backend, indicator, FakeVisionProvider(), clock=clock, monotonic=clock)
        broker.set_guest(False, 1)
        seen.clear()
        made.append(broker)
        return broker, backend, clock, seen
    yield factory
    for broker in made:
        broker.close()
