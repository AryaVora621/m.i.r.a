"""Deterministic camera controls, before any LLM. Wired by the integration owner."""
from mirakit.plugin import Knob, PluginBase, PluginSpec
from .quick_common import phrase_match

LEGACY_CLASSES = ()
DEFAULT_PATTERNS = {
    'off': r'camera off|stop looking|turn (?:the )?camera off',
    'on': r'camera on|turn (?:the )?camera on',
    'look': r'look at this(?: board)?',
    'holding': r'what am i holding',
    'print': r'check (?:the|my) print',
}


class CameraIntent:
    name, mark, log_name = 'intent.camera', 'camera', 'camera'
    done_reply = 'Camera request handled.'
    fail_reply = 'The camera is unavailable.'

    def __init__(self, priority=200, dispatch=None):
        self.priority, self.dispatch = priority, dispatch

    def match(self, text):
        try:
            return phrase_match(text, DEFAULT_PATTERNS)
        except Exception:
            return None

    def handle(self, intent):
        if intent not in DEFAULT_PATTERNS:
            return None
        if self.dispatch is None:
            return 'Camera controls are not connected.'
        try:
            # dispatch returns only a verified acknowledgement or bounded observation text.
            return self.dispatch(intent)
        except Exception:
            return self.fail_reply


class IntentCamera(PluginBase):
    def start(self):
        self.intent = CameraIntent(self.cfg.priority)
        self.ctx.provide('intent', self.intent)

    def bind(self, dispatch):
        """W0 binds dispatch(op) after constructing the brain/broker bridge."""
        self.intent.dispatch = dispatch

    def apply(self, changed, cfg):
        self.cfg = cfg
        self.intent.priority = cfg.priority

    def status(self):
        return {'connected': self.intent.dispatch is not None}


SPEC = PluginSpec(
    name='intent.camera', kind='intent', version='1', machine='listener', provides=('intent',),
    summary='Explicit desk camera controls and observations, with deterministic off.',
    create=lambda ctx, cfg: IntentCamera(ctx, cfg), order=101, required=False,
    default_enabled=False, toggle='live',
    knobs=(Knob('priority', 'int', 200, 'Camera controls run before general intents.', unit='rank', min=0, max=1000),),
    tests=('wall/tests/vision/test_intent_camera.py',),
)
