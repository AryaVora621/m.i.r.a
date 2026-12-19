"""Original-orientation rectangles, fixed colour correction and RAM-only JPEGs."""
import io
import math
from .models import CameraError, strict


def validate_rect(rect):
    strict(rect, ('x', 'y', 'w', 'h'))
    if any(type(v) not in (float, int) or not math.isfinite(v) for v in rect.values()):
        raise CameraError('invalid_region', 400)
    x, y, w, h = (rect[k] for k in ('x', 'y', 'w', 'h'))
    if min(x, y) < 0 or min(w, h) <= 0 or x + w > 1 or y + h > 1:
        raise CameraError('invalid_region', 400)
    return x, y, w, h


def decode(data, max_bytes):
    from PIL import Image
    if not isinstance(data, bytes) or len(data) > max_bytes:
        raise CameraError('frame_too_large', 413)
    try:
        image = Image.open(io.BytesIO(data))
        if image.format != 'JPEG' or image.width * image.height > 4096 * 4096:
            raise ValueError()
        image.load()
        return image.convert('RGB')
    except Exception:
        raise CameraError('invalid_jpeg', 422) from None


def encode(image, max_bytes):
    out = io.BytesIO()
    image.save(out, format='JPEG', quality=92)
    data = out.getvalue()
    if len(data) > max_bytes:
        raise CameraError('frame_too_large', 413)
    return data


def prepare(data, cfg):
    from PIL import Image, ImageDraw
    image = decode(data, cfg.max_frame_bytes)
    if cfg.capture_mode and image.size != (cfg.capture_mode['width'], cfg.capture_mode['height']):
        raise CameraError('unexpected_dimensions', 422)
    channels = [c.point([min(255, round(i * gain)) for i in range(256)]) for c, gain in zip(image.split(), cfg.colour_gains)]
    image = Image.merge('RGB', channels)
    x, y, w, h = cfg.work_mat
    mask = Image.new('L', image.size, 0)
    ImageDraw.Draw(mask).rectangle((math.ceil(x * image.width), math.ceil(y * image.height),
                                    math.floor((x + w) * image.width) - 1, math.floor((y + h) * image.height) - 1), fill=255)
    image = Image.composite(image, Image.new('RGB', image.size), mask)
    return encode(image, cfg.max_frame_bytes), image.width, image.height


def crop(data, rect, rotation, cfg):
    x, y, w, h = validate_rect(rect)
    if type(rotation) is not int or rotation not in (0, 90, 180, 270):
        raise CameraError('invalid_rotation', 400)
    image = decode(data, cfg.max_frame_bytes)
    box = (round(x * image.width), round(y * image.height), round((x + w) * image.width), round((y + h) * image.height))
    if box[2] <= box[0] or box[3] <= box[1]:
        raise CameraError('empty_region', 400)
    image = image.crop(box).rotate(-rotation, expand=True)
    if (x, y, w, h) == (0, 0, 1, 1):
        image.thumbnail((1600, 1600))
    return encode(image, cfg.max_upload_bytes)
