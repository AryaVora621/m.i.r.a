"""Bounded, explicit-owner Agent View task orchestration for the brain.

Call only after trusted intent dispatch, not with page text as authority. The
listener must be idle and the wall must grant presentation before dispatch.
Observation handoff contains markings, never image bytes or camera coordinates.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from uuid import uuid4

from agent_view_client import AgentViewClient, CAPABILITIES, Fence, Result, failure


@dataclass(frozen=True)
class BoardObservation:
    observation_id: str
    markings: tuple[str, ...]
    uncertain: bool
    expires_at_monotonic: float


@dataclass
class Task:
    task_id: str = field(default_factory=lambda: str(uuid4()))
    state: str = "requested"
    fence: Fence | None = None
    revision: str = "unknown"
    steps: int = 0
    last_request_id: str | None = None


@dataclass(frozen=True)
class Update:
    task_id: str
    state: str
    speech: str
    receipt: dict
    card: dict


def update_payload(task: Task, result: Result | None, message: str, *, capability: str | None = None) -> Update:
    """Single adaptation seam for W0's Receipt/Result shared schema validators."""
    request_id = result.request_id if result else task.last_request_id
    receipt = {"version": 1, "task_id": task.task_id, "request_id": request_id,
               "status": result.status if result else task.state, "verified_port": False}
    if result and result.error:
        receipt["error"] = result.error
    if capability:
        receipt["capability"] = capability
        receipt["fallback"] = "static_reference"
    card = {"version": 1, "task_id": task.task_id, "kind": "agent_view", "state": task.state,
            "message": message, "verified_port": False, "presentation_granted": False}
    return Update(task.task_id, task.state, message, receipt, card)


def identify_revision(observation: BoardObservation, now: float) -> str | None:
    if observation.uncertain or observation.expires_at_monotonic <= now:
        return None
    revisions = set()
    for marking in observation.markings:
        revisions.update(re.findall(r"(?<![\d.])(?:1\.1\.2|4\.2\.2|4\.2\.7)(?![\d.])", marking))
    return next(iter(revisions)) if len(revisions) == 1 else None


class AgentViewTasks:
    """One in-memory task, at most 32 steps; W0 persists task metadata separately."""
    def __init__(self, client: AgentViewClient):
        self.client = client
        self.task: Task | None = None

    def _finish(self, task: Task, result: Result, success: str = "Agent View accepted the request; display visibility is not confirmed") -> Update:
        if task.state == "cancelled":
            return update_payload(task, result, "Agent View task was cancelled; late action result discarded")
        if result.fence:
            task.fence = result.fence
        if result.status == "offline":
            task.state = "offline"
        elif result.status == "unsupported":
            task.state = "unsupported"
        elif result.error:
            task.state = "awaiting_owner"
        else:
            task.state = "viewing"
        message = result.error["message"] if result.error else success
        return update_payload(task, result, message)

    async def request(self, spoken: str, *, request_id: str, explicit_owner: bool,
                      observation: BoardObservation | None = None, listener_idle: bool = False,
                      presentation_ready: bool = False) -> Update:
        """Route a bounded spoken command; flags come from trusted integration only."""
        task = self.task or Task()
        task.last_request_id = request_id
        if explicit_owner is not True:
            return update_payload(task, failure(request_id, 403), "Only an explicit owner request can open Agent View")
        text = " ".join(spoken.lower().split())
        if not text or len(text) > 500:
            return update_payload(task, failure(request_id, 422), "Please give a short Agent View request")
        if text in ("stop", "stop agent view", "close agent view", "cancel"):
            return await self.cancel(request_id=request_id)
        if text in ("pause", "pause agent view"):
            return await self.cancel(request_id=request_id, mode="pause")
        capability = "cad_rotate" if "rotate" in text else "cad_highlight" if "cad" in text and "highlight" in text else "verified_ports" if "port" in text else None
        if capability and not CAPABILITIES[capability]:
            task.state = "unsupported"
            self.task = task
            return update_payload(task, failure(request_id, 422, code="unsupported_capability", status="unsupported"),
                "The installed viewer cannot verify physical ports or rotate/highlight CAD. I can show a static reference instead.", capability=capability)
        if task.steps >= 32:
            return update_payload(task, failure(request_id, 429), "This Agent View task reached its step limit; close it before starting another")
        self.task = task
        if not listener_idle or not presentation_ready:
            task.state = "awaiting_owner"
            return update_payload(task, None, "Waiting for voice idle and the wall presentation grant")
        if text in ("show that again", "resume", "resume agent view"):
            if task.fence is None:
                return update_payload(task, failure(request_id, 409), "Select the reference again")
            observed = await self.client.state(request_id=request_id)
            old = task.fence
            fresh = observed.fence
            if fresh is None or (old.session_id, old.session_epoch, old.command_generation) != (fresh.session_id, fresh.session_epoch, fresh.command_generation):
                return self._finish(task, observed if observed.error else failure(request_id, 409))
            task.steps += 1
            result = await self.client.resume(fresh, request_id=request_id, explicit_owner=True)
            return self._finish(task, result)
        if task.fence is not None:
            task.state = "awaiting_owner"
            return update_payload(task, None, "A reference is already open; use a document action or close it first")
        if "board" in text:
            task.state = "capture_needed"
            if observation is None:
                return update_payload(task, None, "I need a clear view of the board markings to identify the revision")
            task.state = "identifying"
            revision = identify_revision(observation, self.client.clock())
            if revision is None:
                task.state = "capture_needed"
                return update_payload(task, None, "Please show the printed board markings more clearly; I cannot identify a single revision")
            task.revision = revision
            if revision != "1.1.2":
                task.state = "unsupported"
                return update_payload(task, failure(request_id, 422, code="unsupported_capability", status="unsupported"),
                    "The markings identify revision " + revision + ", but the installed references cannot verify that revision", capability="revision_reference")
        elif not any(word in text for word in ("ender", "reference", "agent view", "repository")):
            task.state = "awaiting_owner"
            return update_payload(task, failure(request_id, 422), "Agent View only has the pinned Ender-3 repository and 1.1.2 PCB reference")
        task.state = "reference_ready"
        task.steps += 1
        result = await self.client.start(request_id=request_id, explicit_owner=True,
            source_id="ender3-pcb-v112" if task.revision == "1.1.2" else "ender3-repository",
            board_revision=task.revision)
        return self._finish(task, result)

    async def action(self, tool: str, *, request_id: str, explicit_owner: bool,
                     observed_fence: Fence, **arguments) -> Update:
        """Pass a current observed fence/handle, not a camera box or CAD entity."""
        task = self.task or Task()
        task.last_request_id = request_id
        if task.fence is None or task.steps >= 32 or task.fence.session_epoch != observed_fence.session_epoch:
            return update_payload(task, failure(request_id, 409), "Select the reference again")
        task.steps += 1
        result = await self.client.continue_action(observed_fence, tool, request_id=request_id,
                                                   explicit_owner=explicit_owner, **arguments)
        return self._finish(task, result, "Document action accepted. Any highlight is document text, not a verified physical port")

    async def cancel(self, *, request_id: str, mode: str = "close") -> Update:
        """Listener cancellation may call this while an action is in flight."""
        task = self.task or Task()
        if task.fence is None:
            task.state = "awaiting_owner"
            return update_payload(task, failure(request_id, 409), "No known session identity; check Agent View state before closing")
        result = await self.client.stop(task.fence, request_id=request_id, mode=mode)
        if result.error:
            return self._finish(task, result)
        task.state = "cancelled" if mode == "close" else "awaiting_owner"
        task.fence = result.fence
        update = update_payload(task, result, "Agent View closed" if mode == "close" else "Agent View paused")
        if mode == "close":
            self.task = None
        return update
