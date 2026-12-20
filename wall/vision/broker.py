"""Single-frame owner. Privacy invalidation never waits for capture or inference."""
from concurrent.futures import ThreadPoolExecutor
from threading import RLock, Event
import logging
import time
from uuid import uuid4
from .models import CameraError, utc, uuid_field, strict
from .regions import prepare, crop, validate_rect
from .store import MetadataStore


def capture_payload(frame):
    return {k: frame[k] for k in ('capture_id', 'frame_ref', 'width', 'height', 'orientation', 'expires_at', 'privacy_generation', 'quality')}


def observation_payload(result, frame, selection, source, model, generation, now):
    """Conservative v1 observation: text is evidence, never verified electrical mapping."""
    text = result.get('text', '')
    if not isinstance(text, str) or len(text) > 4000:
        raise CameraError('invalid_observation', 422)
    confidence = result.get('confidence', 'low')
    if confidence not in ('low', 'medium', 'high'):
        raise CameraError('invalid_observation', 422)
    return {'schema': 1, 'observation_id': str(uuid4()), 'capture_id': frame['capture_id'],
            'selection_id': selection['selection_id'], 'expires_at': frame['expires_at'],
            'source': source, 'model_id': model, 'markings': [],
            'board': {'manufacturer': None, 'model': None, 'revision': 'unknown', 'evidence': [], 'confidence': 'low'},
            'objects': [], 'limitations': ['Visual observation only; identity and electrical mapping are unverified.'],
            'next_step': 'request_closeup', 'text': text, 'confidence': confidence,
            'region': selection['transform']['rect'], 'transform': selection['transform'],
            'generation': generation, 'privacy_generation': frame['privacy_generation'],
            'captured_at': frame['captured_at'], 'observed_at': utc(now)}


class CameraBroker:
    def __init__(self, config, backend, indicator, provider=None, *, clock=time.time, monotonic=time.monotonic, store=None):
        self.cfg, self.backend, self.indicator, self.provider = config, backend, indicator, provider
        self.clock, self.monotonic = clock, monotonic
        self.store = store or MetadataStore(config.state_file, clock)
        self.lock, self.active = RLock(), False
        # Wall consent is unknown until the authenticated listener pushes it.
        self.privacy_generation = None
        self.frame_epoch = uuid4().int >> 80
        self.pending_lease = None
        # (lease_id, indicator state) of the capture or upload in flight, whose dispatch passed the indicator check.
        self.active_lease = None
        self.voice_off, self.guest = self.store.load_switches()
        self.persist_failed = False
        self.state, self.capture_state = 'off', 'idle'
        self.frame, self.selection = None, None
        self.cancel = Event()
        self.analyses = {}
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='camera-analysis')
        self.cooldown_until = 0

    def _show(self, state, lease=None):
        self.capture_state = state
        # This callback must synchronously acknowledge a real visible indicator.
        if not self.indicator(state, self.privacy_generation, lease):
            if state in ('capturing', 'uploading'):
                raise CameraError('indicator_unavailable', 503)

    def _hold_lease(self):
        # Freshness is checked once, at dispatch. After that the lease, and so the wall indicator, stays up until the
        # bounded capture (2 s) or upload (15 s) ends; letting it lapse mid-flight cancelled a Haiku call whose bytes
        # had already left and hid the indicator while the frame was still being sent. Off, guest and revoke still
        # clear the lease at once.
        pending = self.pending_lease
        if self.active and pending and self.active_lease == (pending['lease_id'], pending['state']):
            pending['deadline'] = self.monotonic() + 5
            pending['expires_at'] = utc(self.clock() + 5)

    def _expire(self):
        self._hold_lease()
        if self.pending_lease and self.pending_lease['deadline'] <= self.monotonic():
            self._invalidate('expiry')
        if self.frame and self.monotonic() >= self.frame['deadline']:
            self._invalidate('expiry')
        if self.capture_state == 'cooldown' and self.monotonic() >= self.cooldown_until:
            self._show('idle')

    def _gate(self, generation=None):
        self._expire()
        if self.privacy_generation is None:
            raise CameraError("privacy_unknown", 403)
        if self.guest:
            raise CameraError('guest_mode', 403)
        if not self.cfg.enabled or self.voice_off:
            raise CameraError('camera_off', 403)
        if not self.backend.available():
            self._invalidate('hardware')
            self.state = 'disabled'
            raise CameraError('device_missing', 503)
        if generation is not None and generation != self.privacy_generation:
            raise CameraError('stale_generation', 409)

    def snapshot(self):
        with self.lock:
            self._expire()
            available = self.backend.available()
            if not available and (self.frame or self.active):
                self._invalidate('hardware')
            if not available:
                self.state = 'disabled'
            return {'state': self.state, 'available': available,
                    'hardware_off': 'unknown' if available else 'disconnected',
                    'privacy_generation': self.privacy_generation, 'frame_epoch': self.frame_epoch, 'mode': self.cfg.capture_mode,
                    'cloud_enabled': self.cfg.cloud_enabled, 'capture_state': self.capture_state,
                    'generation': self.frame['generation'] if self.frame else None,
                    'frames_remaining': int(self.frame is not None),
                    'persist_failed': self.persist_failed}

    def _invalidate(self, reason):
        self.frame_epoch += 1
        self.pending_lease = None
        if hasattr(self.indicator, "clear"):
            self.indicator.clear()
        self.cancel.set()
        self.backend.cancel()
        self.frame = self.selection = None
        for item in self.analyses.values():
            item.pop('observation', None)
            item['state'] = 'cancelled'
            item['error'] = 'privacy_invalidated'
        self.state = 'blocked' if reason == 'guest' else 'off'
        self.cooldown_until = self.monotonic() + 1
        self._show('cooldown')

    def off(self, reason='voice'):
        if reason not in ('voice', 'guest', 'cancel', 'expiry', 'hardware'):
            raise CameraError('invalid_reason', 400)
        with self.lock:
            if reason == 'voice':
                self.voice_off = True
            if reason == 'guest':
                self.guest = True
            # Invalidate first: a storage failure must never leave a frame or upload alive.
            self._invalidate(reason)
            if reason in ('voice', 'guest'):
                self._persist('voice_off' if reason == 'voice' else 'guest', True)
            return {'state': 'off', 'privacy_generation': self.privacy_generation, 'frames_remaining': 0}

    def set_guest(self, enabled, privacy_generation=None):
        if type(enabled) is not bool:
            raise CameraError('invalid_guest', 400)
        with self.lock:
            if privacy_generation is None:
                if not enabled:
                    raise CameraError('generation_required', 400)
            elif type(privacy_generation) is not int or privacy_generation < 0:
                raise CameraError('invalid_generation', 400)
            elif self.privacy_generation is not None:
                if enabled:
                    # Guest on is never stale: apply it and keep the highest generation seen.
                    privacy_generation = max(privacy_generation, self.privacy_generation)
                    if self.guest and privacy_generation == self.privacy_generation:
                        return self.snapshot()
                elif privacy_generation <= self.privacy_generation:
                    # Leaving guest needs a strictly newer generation than the one that entered it.
                    if privacy_generation < self.privacy_generation or self.guest:
                        raise CameraError('stale_generation', 409)
                    return self.snapshot()
            self.guest = enabled
            if privacy_generation is not None:
                self.privacy_generation = privacy_generation
            self._invalidate('guest' if enabled else 'cancel')
            self._persist('guest', enabled)
            return self.snapshot()

    def request_indicator(self, state, generation):
        if state not in ('capturing', 'uploading') or type(generation) is not int:
            raise CameraError('invalid_indicator', 400)
        with self.lock:
            self._gate(generation)
            if self.active:
                raise CameraError('camera_busy', 409)
            lease = self.frame['indicator_lease_id'] if state == 'uploading' and self.frame else str(uuid4())
            if state == 'uploading' and not self.frame:
                raise CameraError('frame_expired', 410)
            if hasattr(self.indicator, 'clear'):
                self.indicator.clear()
            self.pending_lease = dict(lease_id=lease, state=state, privacy_generation=generation,
                                      expires_at=utc(self.clock() + 5), deadline=self.monotonic() + 5)
            return {'indicator_lease_id': lease}

    def lease_snapshot(self):
        with self.lock:
            self._hold_lease()
            pending = self.pending_lease
            if not pending or pending['deadline'] <= self.monotonic():
                return None
            return {k: v for k, v in pending.items() if k != 'deadline'}

    def acknowledge_indicator(self, lease, generation, state):
        with self.lock:
            pending = self.lease_snapshot()
            if not pending or (lease, generation, state) != (pending['lease_id'], pending['privacy_generation'], pending['state']):
                raise CameraError('stale_indicator', 409)
            self._gate(generation)
            return self.indicator.acknowledge(lease, generation, state)

    def indicator_status(self, lease):
        with self.lock:
            pending = self.lease_snapshot()
            acknowledged = bool(pending and pending['lease_id'] == lease and
                                self.indicator(pending['state'], pending['privacy_generation'], lease))
            return {'acknowledged': acknowledged, 'privacy_generation': self.privacy_generation,
                    'state': pending['state'] if pending else None}

    def revoke_indicator(self, lease):
        uuid_field(lease)
        with self.lock:
            if ((self.pending_lease and self.pending_lease['lease_id'] == lease) or
                    (self.frame and self.frame['indicator_lease_id'] == lease)):
                self._invalidate('cancel')
            return {'revoked': True}

    def _persist(self, name, value):
        # The in-memory switch stays authoritative; a failed write is not allowed to undo an off or guest switch.
        try:
            self.store.save_switch(name, value)
        except Exception:
            logging.getLogger('mira.camera').error('privacy switch %s not saved; next start will be blocked', name)
            self.persist_failed = True
            if value:
                try:
                    self.store.mark_switch_failure()
                except OSError:
                    logging.getLogger('mira.camera').error('privacy failsafe marker not written')

    def on(self):
        with self.lock:
            # Clear the voice switch only if every other gate passes; a refused "on" leaves the camera off.
            previous = self.voice_off
            self.voice_off = False
            try:
                self._gate()
            except Exception:
                self.voice_off = previous
                raise
            self.store.save_switch('voice_off', False)
            self.store.save_switch('guest', self.guest)
            self.store.clear_switch_failure()
            self.persist_failed = False
            self.state = 'armed'
            return self.snapshot()

    def capture(self, body):
        strict(body, ('request_id', 'turn_id', 'generation', 'purpose', 'indicator_lease_id', 'consent'), ('requested',))
        uuid_field(body['request_id']); uuid_field(body['turn_id']); uuid_field(body['indicator_lease_id'])
        if type(body['generation']) is not int or body['generation'] < 0 or body['purpose'] not in ('board_identification', 'holding', 'print_check', 'desk_observation', 'solder_check'):
            raise CameraError('invalid_capture', 400)
        strict(body['consent'], ('capture', 'cloud'))
        if body['consent']['capture'] is not True or type(body['consent']['cloud']) is not bool or type(body.get('requested', True)) is not bool:
            raise CameraError('capture_not_authorized', 403)
        with self.lock:
            self._gate()
            if self.active or self.frame:
                raise CameraError('camera_busy', 409)
            self.active = True
            self.cancel = Event()
            cancel, pg = self.cancel, self.privacy_generation
            epoch = self.frame_epoch
            self.state = 'capturing'
            try:
                self._show('capturing', body['indicator_lease_id'])
                self.active_lease = (body['indicator_lease_id'], 'capturing')
            except Exception:
                self.active, self.state = False, 'off'
                self._show('idle')
                raise
        try:
            data = self.backend.capture(cancel, self.cfg.max_frame_bytes)
            data, width, height = prepare(data, self.cfg)
            with self.lock:
                self._gate(pg)
                if cancel.is_set():
                    raise CameraError('cancelled')
                now = self.clock()
                self.frame = dict(capture_id=str(uuid4()), frame_ref=str(uuid4()), width=width, height=height,
                                  orientation=0, expires_at=utc(now + self.cfg.frame_ttl_s), privacy_generation=pg,
                                  quality={'blur': 'unknown', 'exposure': 'unknown'}, captured_at=utc(now),
                                  generation=body['generation'], turn_id=body['turn_id'], purpose=body['purpose'],
                                  requested=body.get('requested', True), cloud=body['consent']['cloud'],
                                  deadline=self.monotonic() + self.cfg.frame_ttl_s, data=data,
                                  indicator_lease_id=body['indicator_lease_id'])
                self.state = 'selecting'
                self._show('idle')
                return capture_payload(self.frame)
        except Exception:
            with self.lock:
                if pg == self.privacy_generation and epoch == self.frame_epoch:
                    self._invalidate('cancel')
            raise
        finally:
            with self.lock:
                self.active, self.active_lease = False, None

    def get_frame(self, ref, privacy_generation):
        with self.lock:
            self._expire()
            if not self.frame or self.frame['frame_ref'] != ref:
                raise CameraError('frame_expired', 410)
            self._gate(privacy_generation)
            return self.frame['data']

    def select(self, body):
        strict(body, ('request_id', 'frame_ref', 'privacy_generation', 'rect', 'rotation'))
        validate_rect(body['rect'])
        with self.lock:
            self.get_frame(body['frame_ref'], body['privacy_generation'])
            if self.active:
                raise CameraError('camera_busy', 409)
            # Validate crop before changing selection; bytes are not retained twice.
            crop(self.frame['data'], body['rect'], body['rotation'], self.cfg)
            self.selection = {'selection_id': str(uuid4()), 'source_frame_ref': body['frame_ref'],
                              'transform': {'rect': dict(body['rect']), 'rotation': body['rotation'], 'coordinates': 'original'},
                              'expires_at': self.frame['expires_at']}
            return dict(self.selection)

    def analyze(self, body):
        strict(body, ('request_id', 'selection_id', 'turn_id', 'generation', 'question', 'provider'), ('consent_id',))
        if not isinstance(body['question'], str) or not 1 <= len(body['question']) <= 1000:
            raise CameraError('invalid_question', 400)
        with self.lock:
            self._gate()
            if self.active:
                raise CameraError('camera_busy', 409)
            if not self.selection or body['selection_id'] != self.selection['selection_id']:
                raise CameraError('stale_selection')
            if body['generation'] != self.frame['generation'] or body['turn_id'] != self.frame['turn_id']:
                raise CameraError('stale_generation')
            if body['provider'] != 'cloud':
                raise CameraError('local_not_installed', 422)
            if not (self.cfg.cloud_enabled and self.cfg.retention_verified and self.cfg.consent_policy_version and self.frame['cloud']):
                raise CameraError('cloud_disabled', 403)
            if self.provider is None:
                raise CameraError('provider_unavailable', 503)
            self.active = True
            analysis_id = str(uuid4())
            self.analyses = {analysis_id: {'state': 'running', 'generation': body['generation']}}
            pg, cancel = self.privacy_generation, self.cancel
            epoch = self.frame_epoch
            self.executor.submit(self._analyze, analysis_id, dict(body), pg, cancel, epoch)
            return {'analysis_id': analysis_id, 'state': 'running'}

    def _analyze(self, analysis_id, body, pg, cancel, epoch):
        data = None
        try:
            with self.lock:
                self._gate(pg)
                if cancel.is_set() or epoch != self.frame_epoch:
                    raise CameraError('cancelled')
                frame, selection = dict(self.frame), dict(self.selection)
                data = crop(frame.pop('data'), selection['transform']['rect'], selection['transform']['rotation'], self.cfg)
                self._show('uploading', self.frame['indicator_lease_id'])
                self.active_lease = (self.frame['indicator_lease_id'], 'uploading')
                self._gate(pg)
                self.store.reserve(frame['requested'], self.cfg.unsolicited_uploads_per_hour)
                self.state = 'analyzing'
            # Provider must check cancel immediately before dispatch, and close on cancellation.
            result = self.provider.analyze(data, body['question'], cancel,
                                           min(15.0, max(0.01, frame['deadline'] - self.monotonic())))
            data = None
            with self.lock:
                self._gate(pg)
                if cancel.is_set():
                    raise CameraError('cancelled')
                observation = observation_payload(result, frame, selection, body['provider'], self.cfg.provider_model,
                                                  body['generation'], self.clock())
                self.analyses[analysis_id] = {'state': 'complete', 'observation': observation, 'generation': body['generation']}
                self.pending_lease = None
                if hasattr(self.indicator, 'clear'):
                    self.indicator.clear()
                self.frame = self.selection = None
                self.state = 'off'
        except Exception as exc:
            with self.lock:
                if pg == self.privacy_generation and epoch == self.frame_epoch:
                    self.analyses[analysis_id] = {'state': 'failed', 'error': exc.code if isinstance(exc, CameraError) else 'provider_unavailable', 'generation': body['generation']}
        finally:
            data = None
            with self.lock:
                self.active, self.active_lease = False, None
                if pg == self.privacy_generation and epoch == self.frame_epoch:
                    self.frame = self.selection = None
                    self.state = 'off'
                    self.cooldown_until = self.monotonic() + 1
                    self._show('cooldown')

    def analysis(self, analysis_id):
        with self.lock:
            self._expire()
            result = self.analyses.get(analysis_id)
            if result is None:
                raise CameraError('analysis_missing', 404)
            if 'observation' in result:
                from datetime import datetime
                if datetime.fromisoformat(result['observation']['expires_at'].replace('Z', '+00:00')).timestamp() <= self.clock():
                    result = self.analyses[analysis_id] = {'state': 'expired'}
            return dict(result)

    def cancel_analysis(self, analysis_id, generation):
        with self.lock:
            result = self.analyses.get(analysis_id)
            if result is None or result.get('generation') != generation:
                raise CameraError('stale_generation')
            self._invalidate('cancel')
            return {'state': 'cancelled'}

    def tick(self):
        with self.lock:
            self._expire()

    def close(self):
        self.off('cancel')
        self.executor.shutdown(wait=True, cancel_futures=True)
        self.store.close()
