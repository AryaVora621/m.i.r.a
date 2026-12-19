"""MPCM v1: !4sBB16sIII header followed by byte_count bytes.

Magic MPCM, version 1, kind (1 audio, 2 end), UUID bytes, sentence index,
sequence, byte count. End has zero bytes and the next sequence number.
HTTP explicitly declares PCM16 little endian, 24000 Hz, mono. EOF is not end.
"""
import struct
import uuid
from .base import FRAME_BYTES, MAX_AUDIO_BYTES

HEADER = struct.Struct("!4sBB16sIII")


def encode_frame(request_id, sentence_index, seq, pcm=b"", end=False):
    if (end and pcm) or (not end and (not pcm or len(pcm) % 2)) or len(pcm) > FRAME_BYTES:
        raise ValueError("invalid frame")
    return HEADER.pack(b"MPCM", 1, 2 if end else 1, uuid.UUID(request_id).bytes,
                       sentence_index, seq, len(pcm)) + pcm


class FrameParser:
    def __init__(self, request):
        self.request = request
        self.buffer = bytearray()
        self.seq = self.total = 0
        self.ended = False

    def feed(self, data):
        if len(data) > 65536:
            raise ValueError("oversized read")
        self.buffer.extend(data)
        result = []
        while len(self.buffer) >= HEADER.size:
            magic, version, kind, rid, sentence, seq, size = HEADER.unpack_from(self.buffer)
            if (self.ended or magic != b"MPCM" or version != 1 or kind not in (1, 2)
                    or rid != uuid.UUID(self.request.request_id).bytes
                    or sentence != self.request.sentence_index or seq != self.seq
                    or size > FRAME_BYTES or size % 2 or (kind == 2 and size)
                    or (kind == 1 and not size)):
                raise ValueError("invalid stream frame")
            if len(self.buffer) < HEADER.size + size:
                break
            pcm = bytes(self.buffer[HEADER.size:HEADER.size + size])
            del self.buffer[:HEADER.size + size]
            self.seq += 1
            self.total += size
            if self.total > MAX_AUDIO_BYTES:
                raise ValueError("audio duration exceeded")
            if kind == 2:
                self.ended = True
            else:
                result.append(pcm)
        if self.ended and self.buffer:
            raise ValueError("trailing stream bytes")
        return result

    def finish(self):
        if not self.ended or self.buffer or not self.total:
            raise ValueError("truncated or empty stream")
