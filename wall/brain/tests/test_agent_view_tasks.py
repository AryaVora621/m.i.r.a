import asyncio

from agent_view_client import Fence
from agent_view_tasks import AgentViewTasks, BoardObservation, identify_revision
from test_agent_view_client import fake, metadata, rid


def ask(tasks, text, **kwargs):
    return asyncio.run(tasks.request(text, request_id=rid(), explicit_owner=True,
                                    listener_idle=True, presentation_ready=True, **kwargs))


def observation(client, *markings, uncertain=False, expired=False):
    return BoardObservation(rid(), markings, uncertain, client.clock() + (-1 if expired else 60))


def test_board_evidence_selects_exact_reference(fake):
    api, client = fake
    tasks = AgentViewTasks(client)
    assert ask(tasks, "show this board").state == "capture_needed"
    update = ask(tasks, "show this board", observation=observation(client, "Creality V1.1.2"))
    assert update.state == "viewing"
    assert api.calls[-1][1]["source_id"] == "ender3-pcb-v112"
    assert update.receipt["verified_port"] is False
    assert update.card["presentation_granted"] is False
    assert "visibility is not confirmed" in update.speech


def test_wrong_conflicting_and_expired_revision(fake):
    api, client = fake
    for obs, state in [(observation(client, "V4.2.2"), "unsupported"),
                       (observation(client, "V1.1.2", "V4.2.7"), "capture_needed"),
                       (observation(client, "V1.1.2", uncertain=True), "capture_needed"),
                       (observation(client, "V1.1.2", expired=True), "capture_needed")]:
        assert ask(AgentViewTasks(client), "show board", observation=obs).state == state
    assert not api.calls


def test_cad_and_port_claims_are_unsupported(fake):
    api, client = fake
    for spoken, capability in [("rotate the cad", "cad_rotate"), ("highlight in cad", "cad_highlight"), ("find the port", "verified_ports")]:
        update = ask(AgentViewTasks(client), spoken)
        assert update.state == "unsupported"
        assert update.receipt["capability"] == capability
        assert update.receipt["error"]["code"] == "unsupported_capability"
        assert update.receipt["verified_port"] is False
    assert not api.calls


def test_voice_and_wall_gate_and_nudge(fake):
    api, client = fake
    tasks = AgentViewTasks(client)
    update = asyncio.run(tasks.request("show ender reference", request_id=rid(), explicit_owner=True))
    assert update.state == "awaiting_owner" and not api.calls
    update = asyncio.run(tasks.request("show ender reference", request_id=rid(), explicit_owner=False,
                                      listener_idle=True, presentation_ready=True))
    assert update.receipt["error"]["code"] == "unauthorized" and not api.calls


def test_offline_and_resume_and_cancel(fake):
    api, client = fake
    tasks = AgentViewTasks(client)
    api.post_code = 503
    assert ask(tasks, "show ender reference").speech == "Agent View is offline"
    client._offline_until = 0
    api.post_code = 200
    assert ask(tasks, "show ender reference").state == "viewing"
    assert ask(tasks, "pause").state == "awaiting_owner"
    assert ask(tasks, "show that again").state == "viewing"
    update = ask(tasks, "stop")
    assert update.state == "cancelled" and tasks.task is None


def test_document_action_and_null_frame_not_completion(fake):
    api, client = fake
    tasks = AgentViewTasks(client)
    ask(tasks, "show ender reference")
    update = asyncio.run(tasks.action("highlight", request_id=rid(), explicit_owner=True,
                                     observed_fence=Fence.from_state(api.current), handle="c" * 16))
    assert update.state == "viewing"
    assert "not a verified physical port" in update.speech
    assert update.receipt["status"] == "accepted"
    assert update.card["presentation_granted"] is False
