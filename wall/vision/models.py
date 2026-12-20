"""Bounded configuration and wire helpers pending shared v1 validation."""
from dataclasses import dataclass, fields
from datetime import datetime, timezone
from pathlib import PurePosixPath
from uuid import UUID
import math


class CameraError(Exception):
    def __init__(self, code, status=409):
        self.code, self.status = code, status
        super().__init__(code)


def utc(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat().replace('+00:00', 'Z')


def uuid_field(value):
    try:
        return str(UUID(value))
    except (ValueError, TypeError, AttributeError):
        raise CameraError('invalid_id', 400) from None


def strict(body, required, optional=()):
    if not isinstance(body, dict) or set(body) - set(required) - set(optional) or set(required) - set(body):
        raise CameraError('invalid_fields', 400)
    return body


@dataclass(frozen=True)
class VisionConfig:
    enabled: bool = False
    cloud_enabled: bool = False
    local_enabled: bool = False
    device_by_id: str = ''
    capture_mode: dict = None
    frame_ttl_s: float = 60
    max_frame_bytes: int = 8388608
    max_upload_bytes: int = 4194304
    max_inflight: int = 1
    unsolicited_uploads_per_hour: int = 6
    guest_allowed: bool = False
    provider: str = ''
    provider_model: str = ''
    consent_policy_version: str = ''
    retention_verified: bool = False
    watch_enabled: bool = False
    token_file: str = ''
    # Held only by the wall proxy: it may acknowledge the visible indicator and read state, nothing else.
    wall_token_file: str = ''
    api_key_file: str = ''
    state_file: str = ''
    colour_gains: tuple = (1.0, 1.0, 1.0)
    work_mat: tuple = (0.0, 0.0, 1.0, 1.0)
    # Seconds of stream dropped in RAM before the kept frame. Measured on the nano Sonix 2026-12-20: frame 0 is
    # near black (mean RGB about 19), frame 1 on is exposed. Capped at 0.33 s, at most ten frames at 30 fps.
    warmup_s: float = 0.0

    @classmethod
    def from_dict(cls, values):
        if set(values) - {f.name for f in fields(cls)}:
            raise ValueError('unknown vision configuration key')
        return cls(**values)

    def __post_init__(self):
        for key in ('enabled', 'cloud_enabled', 'local_enabled', 'guest_allowed', 'retention_verified', 'watch_enabled'):
            if type(getattr(self, key)) is not bool:
                raise ValueError('invalid boolean configuration')
        if self.guest_allowed or self.max_inflight != 1:
            raise ValueError('guest capture prohibited; max_inflight must be one')
        if not 0 < self.frame_ttl_s <= 60 or not math.isfinite(self.frame_ttl_s):
            raise ValueError('invalid frame TTL')
        if type(self.warmup_s) not in (int, float) or not math.isfinite(self.warmup_s) or not 0 <= self.warmup_s <= 0.33:
            raise ValueError('invalid warm-up')
        for key, upper in (('max_frame_bytes', 8388608), ('max_upload_bytes', 4194304), ('unsolicited_uploads_per_hour', 60)):
            v = getattr(self, key)
            if type(v) is not int or not 0 <= v <= upper or (key != 'unsolicited_uploads_per_hour' and v == 0):
                raise ValueError('invalid byte or quota limit')
        if self.device_by_id and (PurePosixPath(self.device_by_id).parent != PurePosixPath('/dev/v4l/by-id') or '..' in self.device_by_id):
            raise ValueError('device must be a configured by-id entry')
        if self.capture_mode is not None:
            strict(self.capture_mode, ('width', 'height', 'fourcc'))
            if self.capture_mode['fourcc'] != 'MJPG' or any(type(self.capture_mode[k]) is not int or not 1 <= self.capture_mode[k] <= 4096 for k in ('width', 'height')):
                raise ValueError('invalid capture mode')
        if len(self.colour_gains) != 3 or any(not math.isfinite(v) or not 0.25 <= v <= 4 for v in self.colour_gains):
            raise ValueError('invalid fixed colour gains')
        from .regions import validate_rect
        validate_rect(dict(zip(('x', 'y', 'w', 'h'), self.work_mat)))
