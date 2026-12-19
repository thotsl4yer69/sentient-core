"""Phase 9 multi-model swapping: manager queueing, vision task, decision flag."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from sc.modelswap import (
    DecisionTriage,
    PickerClient,
    SwapError,
    SwapManager,
    describe_snapshot,
    find_camera,
    parse_cameras,
    parse_decision,
    parse_role_models,
)
from sc.tasks import Registry, TaskContext, available_tasks


class FakeSwapper:
    def __init__(self, fail=()):
        self.used: list[str] = []
        self.fail = set(fail)

    async def use(self, model_id: str) -> None:
        if model_id in self.fail:
            raise SwapError(f"swap to {model_id} failed")
        self.used.append(model_id)


def settings(**over):
    base = {"model_swap": True, "model_chat_id": "chat-4b",
                "model_roles": ("vision:vl-2b", "decision:small-0.6b"),
                "model_swap_idle_s": 120.0, "vision_cameras": (),
                "vision_snapshot_dir": "/tmp/snaps", "decision_triage": False,
                "decision_threshold": 0.85}
    base.update(over)
    return SimpleNamespace(**base)


def manager(swapper=None, clock=None, turn_active=None, **over):
    return SwapManager(settings(**over), swapper=swapper or FakeSwapper(),
                       turn_active=turn_active, clock=clock)


# ── config parsing ────────────────────────────────────────────────────────

def test_parse_role_models_rejects_bad_entries():
    assert parse_role_models(["vision:vl-2b"]) == {"vision": "vl-2b"}
    for bad in (["vision"], ["eyes:vl-2b"], ["vision:"], ["vision:a", "vision:b"]):
        with pytest.raises(ValueError):
            parse_role_models(bad)


def test_parse_cameras_empty_by_default_and_shapes():
    assert parse_cameras(()) == ()
    cams = parse_cameras(["front door:camera.front_door:binary_sensor.door_person",
                          "driveway:camera.driveway"])
    assert cams[0].trigger_entities == ("binary_sensor.door_person",)
    assert find_camera(cams, "Front Door").entity == "camera.front_door"
    assert find_camera(cams, "backyard") is None
    for bad in (["front door"], ["x:light.lamp"], ["a:camera.a", "a:camera.b"]):
        with pytest.raises(ValueError):
            parse_cameras(bad)


# ── swap manager ──────────────────────────────────────────────────────────

async def test_borrow_swaps_and_idle_swaps_back():
    swapper = FakeSwapper()
    now = [1000.0]
    mgr = manager(swapper, clock=lambda: now[0])
    seen = await mgr.borrow("vision", lambda: _value("a driveway"))
    assert seen == "a driveway"
    assert swapper.used == ["vl-2b"]
    assert mgr.state.resident_role == "vision"
    assert mgr.state.status == "Cortana is looking…"
    assert await mgr.tick() is False          # idle timeout not reached
    now[0] += 121
    assert await mgr.tick() is True           # swap back to chat
    assert swapper.used == ["vl-2b", "chat-4b"]
    assert mgr.state.resident_role == "chat"
    assert mgr.state.last_swap == "vision -> chat (chat-4b)"


async def _value(v):
    return v


async def test_same_role_borrow_does_not_swap_twice():
    swapper = FakeSwapper()
    mgr = manager(swapper)
    await mgr.borrow("vision", lambda: _value(1))
    await mgr.borrow("vision", lambda: _value(2))
    assert swapper.used == ["vl-2b"]


async def test_never_swaps_mid_turn_but_task_borrow_may():
    swapper = FakeSwapper()
    active = [True]
    mgr = manager(swapper, turn_active=lambda: active[0])
    task = asyncio.create_task(mgr.borrow("vision", lambda: _value(1)))
    await asyncio.sleep(0.6)
    assert swapper.used == []                 # queued behind the turn
    assert mgr.state.queued == ["vision"]
    active[0] = False
    assert await task == 1
    assert swapper.used == ["vl-2b"]
    # A task borrow during its own turn swaps immediately (generation paused).
    active[0] = True
    assert await mgr.borrow("decision", lambda: _value(2), during_turn=True) == 2
    assert swapper.used == ["vl-2b", "small-0.6b"]


async def test_failed_swap_leaves_resident_and_queue_clean():
    mgr = manager(FakeSwapper(fail={"vl-2b"}))
    with pytest.raises(SwapError):
        await mgr.borrow("vision", lambda: _value(1))
    assert mgr.state.resident_role == "chat"
    assert mgr.state.queued == []
    assert mgr.state.busy is False


async def test_unconfigured_role_and_swap_off_refuse():
    mgr = manager(model_roles=())
    with pytest.raises(SwapError, match="no vision model"):
        await mgr.borrow("vision", lambda: _value(1))
    mgr = manager(model_swap=False)
    with pytest.raises(SwapError, match="swapping is off"):
        await mgr.borrow("vision", lambda: _value(1))


async def test_picker_client_waits_and_reports_failure():
    calls = []
    state = {"current": "chat-4b", "busy": False,
             "models": [{"id": "chat-4b"}, {"id": "vl-2b"}]}

    async def http(method, path, body):
        calls.append((method, path, body))
        if method == "POST":
            state["busy"] = True
            state["current"] = "vl-2b"
            state["busy"] = False
        return dict(state)

    client = PickerClient(http=http, poll_s=0)
    await client.use("vl-2b")
    assert ("POST", "/use", {"id": "vl-2b"}) in calls
    with pytest.raises(SwapError, match="isn't installed"):
        await client.use("nope")


# ── vision ────────────────────────────────────────────────────────────────

class FakeLLM:
    def __init__(self, text="A person is at the door."):
        self.text = text
        self.messages = None

    async def complete(self, messages, max_tokens=160):
        self.messages = messages
        return self.text


async def test_describe_snapshot_sends_image_and_question():
    llm = FakeLLM()
    out = await describe_snapshot(llm, b"\xff\xd8jpeg", "front door", "who is it?")
    assert out == "A person is at the door."
    content = llm.messages[0]["content"]
    assert content[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert "who is it?" in content[0]["text"]


def _ctx(tmp_path, **over):
    base = {"person": "jack", "settings": settings(
        vision_cameras=("front door:camera.front_door",),
        vision_snapshot_dir=str(tmp_path)),
        "swap": manager(), "llm": FakeLLM()}
    base.update(over)
    return TaskContext(**base)


async def test_look_at_camera_refuses_empty_allowlist(tmp_path):
    reg = Registry(settings())
    ctx = _ctx(tmp_path, settings=settings(vision_cameras=()))
    outcome = await reg.run("look_at_camera",
                            {"camera": "front door", "question": "", "room": ""}, ctx)
    assert not outcome.ok and "allowlisted" in outcome.note


async def test_look_at_camera_refuses_unlisted_camera(tmp_path):
    reg = Registry(settings())
    outcome = await reg.run("look_at_camera",
                            {"camera": "backyard", "question": "", "room": ""},
                            _ctx(tmp_path))
    assert not outcome.ok and "isn't one Jack allowlisted" in outcome.note


async def test_look_at_camera_end_to_end(tmp_path, monkeypatch):
    from sc import tasks

    async def fake_script(task, args, ctx, what, data):
        (tmp_path / data["filename"]).write_bytes(b"\xff\xd8jpeg-bytes")
        from sc.tasks import TaskOutcome
        return TaskOutcome(True, f"Done: {what}")

    monkeypatch.setattr(tasks, "_run_keep_script", fake_script)
    remembered = []
    ctx = _ctx(tmp_path, remember=remembered.append)
    # snapshot script presence is an availability concern; handler path only
    outcome = await Registry(settings()).run(
        "look_at_camera", {"camera": "front door", "question": "who?", "room": ""}, ctx)
    assert outcome.ok, outcome.note
    assert "person is at the door" in outcome.note
    assert remembered and "front door" in remembered[0]
    assert ctx.swap.state.resident_role == "vision"   # swap-back is the idle tick's job
    assert outcome.data["model_role"] == "vision"


def test_vision_not_available_without_allowlist_or_script(tmp_path):
    assert "look_at_camera" not in available_tasks(_ctx(tmp_path, home=None))


# ── decision triage ───────────────────────────────────────────────────────

def test_parse_decision_fails_quiet():
    assert parse_decision('{"act": true, "score": 0.9, "reason": "smoke"}').act
    assert not parse_decision("yes definitely").act
    assert parse_decision('{"act": true, "score": 7}').score == 1.0


async def test_decision_triage_off_returns_none():
    triage = DecisionTriage(settings(decision_triage=False))
    assert await triage.triage("smoke alarm") is None


async def test_decision_triage_threshold_gates_in_code():
    llm = FakeLLM('{"act": true, "score": 0.5, "reason": "maybe"}')
    triage = DecisionTriage(settings(decision_triage=True),
                            manager=manager(), llm=llm)
    decision = await triage.triage("motion in driveway")
    assert decision is not None and not decision.act
    assert "below threshold" in decision.reason


def test_registry_model_roles():
    reg = Registry(settings())
    assert reg.get("look_at_camera").model_role == "vision"
    assert all(t.model_role == "chat" for t in reg.tasks if t.name != "look_at_camera")
