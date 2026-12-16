"""ATHENA's move files: what tools/vrma/motion.mjs promises about them, checked on Lillith's skeleton.

Pure Python (no numpy): reads the .vrma clips and lillith.vrm, runs forward kinematics on the
normalized skeleton the way three-vrm plays them, and checks the things that make a move look wrong:
feet through the floor, a jump with no airtime, loops that jump at the seam, keyed moves with stiff
rest-pose fingers, and move files the pip package would leave behind.
"""

from __future__ import annotations

import ast
import json
import math
import re
import struct
from fnmatch import fnmatch
from functools import cache
from pathlib import Path

import pytest

from sc.avatar.server import WEB, list_moves

ROOT = Path(__file__).resolve().parents[2]
MOVES = WEB / "moves"
FPS = 30
KNEE_RADIUS = 0.055
LOOPS = ("idle", "talk")
FINGER = re.compile(r"Thumb|Index|Middle|Ring|Little")
KEYED = ("wave", "raise-arms", "turn-around", "blow-kiss", "nod", "spell")

PARENT = {
    "spine": "hips", "chest": "spine", "upperChest": "chest", "neck": "upperChest", "head": "neck",
    "leftShoulder": "upperChest", "leftUpperArm": "leftShoulder", "leftLowerArm": "leftUpperArm",
    "leftHand": "leftLowerArm", "rightShoulder": "upperChest", "rightUpperArm": "rightShoulder",
    "rightLowerArm": "rightUpperArm", "rightHand": "rightLowerArm", "leftUpperLeg": "hips",
    "leftLowerLeg": "leftUpperLeg", "leftFoot": "leftLowerLeg", "leftToes": "leftFoot",
    "rightUpperLeg": "hips", "rightLowerLeg": "rightUpperLeg", "rightFoot": "rightLowerLeg", "rightToes": "rightFoot",
}
BODY = ["hips", *PARENT]


# ── quaternions [x, y, z, w] ─────────────────────────────────────────────
def qmul(a, b):
    ax, ay, az, aw = a
    bx, by, bz, bw = b
    return (aw * bx + ax * bw + ay * bz - az * by, aw * by - ax * bz + ay * bw + az * bx,
            aw * bz + ax * by - ay * bx + az * bw, aw * bw - ax * bx - ay * by - az * bz)


def qrot(q, v):
    x, y, z, w = q
    vx, vy, vz = v
    tx, ty, tz = 2 * (y * vz - z * vy), 2 * (z * vx - x * vz), 2 * (x * vy - y * vx)
    return (vx + w * tx + y * tz - z * ty, vy + w * ty + z * tx - x * tz, vz + w * tz + x * ty - y * tx)


def qangle(a, b):
    d = abs(sum(x * y for x, y in zip(a, b, strict=True)))
    return math.degrees(2 * math.acos(min(1.0, d)))


# ── glTF binary ──────────────────────────────────────────────────────────
def read_glb(path: Path):
    data = path.read_bytes()
    magic, _, _ = struct.unpack_from("<III", data, 0)
    assert magic == 0x46546C67, f"{path.name} is not a GLB"
    jlen = struct.unpack_from("<I", data, 12)[0]
    doc = json.loads(data[20:20 + jlen])
    bin_start = 20 + jlen + 8

    def accessor(i):
        a = doc["accessors"][i]
        view = doc["bufferViews"][a["bufferView"]]
        n = {"SCALAR": 1, "VEC3": 3, "VEC4": 4}[a["type"]]
        assert a["componentType"] == 5126
        off = bin_start + view.get("byteOffset", 0) + a.get("byteOffset", 0)
        flat = struct.unpack_from(f"<{a['count'] * n}f", data, off)
        return [flat[k:k + n] for k in range(0, len(flat), n)] if n > 1 else list(flat)

    return doc, accessor


def node_positions(doc):
    parent = {c: i for i, x in enumerate(doc["nodes"]) for c in x.get("children", [])}
    memo = {}

    def world(i):  # (position, rotation) of node i
        if i not in memo:
            x = doc["nodes"][i]
            assert "matrix" not in x and x.get("scale", [1, 1, 1]) == [1, 1, 1], "only plain TRS nodes"
            t, r = tuple(x.get("translation", (0, 0, 0))), tuple(x.get("rotation", (0, 0, 0, 1)))
            if i in parent:
                pp, pr = world(parent[i])
                rt = qrot(pr, t)
                memo[i] = ((pp[0] + rt[0], pp[1] + rt[1], pp[2] + rt[2]), qmul(pr, r))
            else:
                memo[i] = (t, r)
        return memo[i]

    return lambda i: world(i)[0]


@cache
def skeleton():
    """Lillith's rest skeleton in VRM 1.0 axes (she is a VRM 0.x, so x and z are turned round)."""
    doc, _ = read_glb(WEB / "models" / "lillith.vrm")
    pos = node_positions(doc)
    bones = {h["bone"]: h["node"] for h in doc["extensions"]["VRM"]["humanoid"]["humanBones"]}
    out = {}
    for b, n in bones.items():
        x, y, z = pos(n)
        out[b] = (-x, y, -z)
    ground = min(out[b][1] for b in ("leftFoot", "rightFoot", "leftToes", "rightToes") if b in out)
    return out, ground


@cache
def move(name: str):
    doc, accessor = read_glb(MOVES / f"{name}.vrma")
    bones = doc["extensions"]["VRMC_vrm_animation"]["humanoid"]["humanBones"]
    node_bone = {v["node"]: b for b, v in bones.items()}
    anim = doc["animations"][0]
    rot, hips, times = {}, None, None
    for ch in anim["channels"]:
        s = anim["samplers"][ch["sampler"]]
        b = node_bone[ch["target"]["node"]]
        times = accessor(s["input"])
        if ch["target"]["path"] == "rotation":
            rot[b] = accessor(s["output"])
        elif b == "hips":
            hips = accessor(s["output"])
    rest_hips_y = node_positions(doc)(bones["hips"]["node"])[1]
    frames = [{"rot": {b: r[i] for b, r in rot.items()}, "hips": hips[i]} for i in range(len(times))]
    return {"frames": frames, "times": times, "rest_hips_y": rest_hips_y, "extras": doc["asset"].get("extras", {})}


def fk(frame, rest_hips_y):
    return fk_full(frame, rest_hips_y)[0]


def fk_full(frame, rest_hips_y):
    """World positions and world rotations of the body bones."""
    pos, _ = skeleton()
    scale = pos["hips"][1] / rest_hips_y
    world_p, world_q = {}, {}
    for b in BODY:
        if b not in pos:
            continue
        r = frame["rot"].get(b, (0, 0, 0, 1))
        if b == "hips":
            world_q[b], world_p[b] = r, tuple(v * scale for v in frame["hips"])
            continue
        p = PARENT[b]
        while p not in pos:
            p = PARENT[p]
        world_q[b] = qmul(world_q[p], r)
        off = qrot(world_q[p], tuple(c - d for c, d in zip(pos[b], pos[p], strict=True)))
        world_p[b] = tuple(c + d for c, d in zip(world_p[p], off, strict=True))
    return world_p, world_q


def sub(a, b):
    return tuple(x - y for x, y in zip(a, b, strict=True))


def angle(a, b):
    na, nb = math.dist(a, (0, 0, 0)), math.dist(b, (0, 0, 0))
    return math.degrees(math.acos(max(-1.0, min(1.0, sum(x * y for x, y in zip(a, b, strict=True)) / (na * nb)))))


def arm(world_p, world_q, side):
    """One arm in a frame: fingertips from the shoulder (out, up, forward), elbow bend, palm's up component."""
    sign = 1 if side == "left" else -1  # her left is +X
    hand_q = world_q[f"{side}Hand"]
    tip = tuple(c + d for c, d in zip(world_p[f"{side}Hand"], qrot(hand_q, (sign * 0.09, 0, 0)), strict=True))
    rel = sub(tip, world_p[f"{side}UpperArm"])
    upper = sub(world_p[f"{side}LowerArm"], world_p[f"{side}UpperArm"])
    lower = sub(world_p[f"{side}Hand"], world_p[f"{side}LowerArm"])
    return {"tip": tip, "out": rel[0] * sign, "up": rel[1], "fwd": rel[2], "elbow": angle(upper, lower),
            "palm_up": qrot(hand_q, (0, -1, 0))[1]}


def mouth(world_p, world_q):
    return tuple(c + d for c, d in zip(world_p["head"], qrot(world_q["head"], (0, 0.035, 0.085)), strict=True))


def clearance(world_p):
    """How far her lowest contact point (ankle, toe joint, knee) is above the floor, in metres."""
    pos, ground = skeleton()
    low = math.inf
    for s in ("left", "right"):
        low = min(low, world_p[f"{s}Foot"][1] - pos[f"{s}Foot"][1], world_p[f"{s}LowerLeg"][1] - KNEE_RADIUS - ground)
        if f"{s}Toes" in world_p:
            low = min(low, world_p[f"{s}Toes"][1] - pos[f"{s}Toes"][1])
    return low


def track(name):
    m = move(name)
    return [clearance(fk(f, m["rest_hips_y"])) for f in m["frames"]]


ALL = sorted(p.stem for p in MOVES.glob("*.vrma"))


def test_every_move_listed_has_a_file_and_every_file_is_refined():
    assert [m["name"] for m in list_moves(WEB)] == ALL
    names = json.loads((MOVES / "moves.json").read_text(encoding="utf-8"))
    assert set(names) == set(ALL)
    for name in ALL:
        assert move(name)["extras"].get("athenaMotion", 0) >= 1, f"{name}.vrma has not been through motion.mjs"


@pytest.mark.parametrize("name", ALL)
def test_her_feet_stay_on_the_floor(name):
    lows = track(name)
    first, last = move(name)["extras"].get("phases", {}).get("air", (0, -1))
    air = set(range(first, last + 1))
    grounded = [c for i, c in enumerate(lows) if i not in air]
    assert min(lows) > -0.01, f"{name}: a foot or knee goes {-min(lows) * 100:.1f} cm through the floor"
    assert max(grounded) < 0.01, f"{name}: she floats {max(grounded) * 100:.1f} cm above the floor"


@pytest.mark.parametrize("name", ALL)
def test_no_bone_snaps_between_frames(name):
    m = move(name)
    worst = 0.0
    for a, b in zip(m["frames"], m["frames"][1:], strict=False):
        dy = abs(a["hips"][1] - b["hips"][1]) * (skeleton()[0]["hips"][1] / m["rest_hips_y"])
        worst = max(worst, dy)
    assert worst < 0.12, f"{name}: the hips jump {worst * 100:.0f} cm in one frame"


def test_the_jump_crouches_leaves_the_floor_and_lands():
    lows = track("jump")
    times = move("jump")["times"]
    off = [t for t, c in zip(times, lows, strict=True) if c > 0.02]
    assert off, "she never leaves the floor"
    flight = off[-1] - off[0]
    assert 0.3 <= flight <= 0.8, f"{flight:.2f} s in the air"
    assert max(lows) >= 0.2, f"her feet only clear the floor by {max(lows) * 100:.0f} cm"
    assert times[-1] <= 2.8, f"the jump takes {times[-1]:.1f} s"
    m = move("jump")
    scale = skeleton()[0]["hips"][1] / m["rest_hips_y"]
    stand = m["frames"][0]["hips"][1] * scale
    before = [f["hips"][1] * scale for f, t in zip(m["frames"], times, strict=True) if t < off[0]]
    assert stand - min(before) > 0.08, "no crouch before take-off"
    idle, last = move("idle")["frames"][0], m["frames"][-1]
    assert max(qangle(idle["rot"][b], last["rot"][b]) for b in idle["rot"] if b in last["rot"]) < 15, "she does not end standing"


@pytest.mark.parametrize("name", LOOPS)
def test_loops_have_no_seam(name):
    f = move(name)["frames"]
    seam = max(qangle(f[0]["rot"][b], f[-1]["rot"][b]) for b in f[0]["rot"])
    assert seam < 5, f"{name}: the loop jumps {seam:.0f} degrees where it restarts"


@pytest.mark.parametrize("name", KEYED)
def test_keyed_moves_start_and_end_in_the_idle_and_keep_its_hands(name):
    idle, m = move("idle")["frames"], move(name)["frames"]
    for f, i in ((m[0], idle[0]), (m[-1], idle[(len(m) - 1) % (len(idle) - 1)])):
        assert max(qangle(f["rot"][b], i["rot"][b]) for b in i["rot"]) < 3, f"{name} does not blend from and to idle"
    assert any(b.startswith("rightIndex") for b in m[0]["rot"]), f"{name}: flat rest-pose fingers"


def test_the_pip_package_carries_every_page_file():
    found = re.search(r'^"sc\.avatar"\s*=\s*(\[.*?\])\s*$', (ROOT / "pyproject.toml").read_text(encoding="utf-8"), re.MULTILINE)
    assert found, "pyproject.toml has no package-data for sc.avatar"
    patterns = ast.literal_eval(found.group(1))
    base = ROOT / "sc" / "avatar"
    for path in WEB.rglob("*"):
        if path.is_file() and not path.name.startswith("."):
            rel = path.relative_to(base).as_posix()
            assert any(fnmatch(rel, p) and rel.count("/") == p.count("/") for p in patterns), f"{rel} is left out of the package"


@pytest.mark.parametrize("name", ALL)
def test_no_stiff_arm_held_out_in_front_at_shoulder_height(name):
    """A straight arm pushed forward at or above her shoulder reads as a salute (the old blow kiss,
    nod and spell all did it). Arms overhead (raise your arms) and out to the side are fine."""
    m = move(name)
    for i, f in enumerate(m["frames"]):
        wp, wq = fk_full(f, m["rest_hips_y"])
        for side in ("left", "right"):
            a = arm(wp, wq, side)
            stiff = a["elbow"] < 35 and a["up"] > -0.08 and a["fwd"] > 0.3
            assert not stiff, (f"{name} at {m['times'][i]:.2f} s: her {side} arm is held out straight in front "
                               f"(elbow {a['elbow']:.0f}°, hand {a['up'] * 100:+.0f} cm from her shoulder)")


def test_the_kiss_touches_her_lips_then_goes_out_low_with_the_palm_up():
    m = move("blow-kiss")
    arms = []
    for f in m["frames"]:
        wp, wq = fk_full(f, m["rest_hips_y"])
        arms.append((arm(wp, wq, "right"), math.dist(arm(wp, wq, "right")["tip"], mouth(wp, wq))))
    lips = min(range(len(arms)), key=lambda i: arms[i][1])
    assert arms[lips][1] < 0.06, f"her fingertips only come within {arms[lips][1] * 100:.0f} cm of her lips"
    after = arms[lips:]
    send = max(range(len(after)), key=lambda i: after[i][0]["fwd"])
    a = after[send][0]
    assert a["fwd"] > 0.35, "the kiss is not sent toward the camera"
    assert a["up"] < 0.05, f"the hand goes out {a['up'] * 100:.0f} cm above her shoulder"
    assert a["elbow"] > 35, f"the arm is near straight ({a['elbow']:.0f}°)"
    assert a["palm_up"] > 0.6, "the palm does not face up as the kiss goes out"
    assert max(x["up"] for x, _ in after) < 0.2, "the hand rises above her face after the kiss"


@pytest.mark.parametrize("name", sorted(set(ALL) - set(LOOPS)))
def test_one_shot_moves_start_and_end_standing(name):
    # The page cross-fades into a move in 0.35 s and out in 0.5 s: a move that starts or ends low
    # drops her to the floor or pops her up in that time.
    idle_y = move("idle")["frames"][0]["hips"][1] / move("idle")["rest_hips_y"]
    m = move(name)
    for where, f in (("starts", m["frames"][0]), ("ends", m["frames"][-1])):
        y = f["hips"][1] / m["rest_hips_y"]
        assert abs(y - idle_y) < 0.06, f"{name} {where} {abs(y - idle_y) * 100:.0f}% of her height away from standing"
        idle = move("idle")["frames"][0]["rot"]
        worst, bone = max((qangle(f["rot"][b], idle[b]), b) for b in idle if b in f["rot"] and not FINGER.search(b))
        assert worst < (45 if name == "jump" else 15), f"{name} {where} with {bone} {worst:.0f}° from standing: it snaps in the cross-fade"


@pytest.mark.parametrize(("name", "most_lean"), [("kneel", 25), ("crouch", 32)])
def test_she_stays_upright_with_her_head_up_when_low(name, most_lean):
    m = move(name)
    stand = m["frames"][0]["hips"][1]
    low = min(f["hips"][1] for f in m["frames"])
    for i, f in enumerate(m["frames"]):
        if f["hips"][1] > low + 0.25 * (stand - low):
            continue
        wp, wq = fk_full(f, m["rest_hips_y"])
        torso = sub(wp["neck"], wp["hips"])
        lean = math.degrees(math.atan2(torso[2], torso[1]))
        face = qrot(wq["head"], (0, 0, 1))
        down = math.degrees(math.atan2(-face[1], math.hypot(face[0], face[2])))
        assert lean < most_lean, f"{name} at {m['times'][i]:.2f} s: she hunches {lean:.0f}° forward"
        assert down < 30, f"{name} at {m['times'][i]:.2f} s: her head hangs {down:.0f}° down"


def test_hanging_hair_gets_weight_when_a_vrm_loads():
    """Lillith's hair springs ship with no gravity, so long hair floated up past her head whenever she
    crouched, knelt or sat. The page weighs hair that hangs down as soon as a VRM loads."""
    src = (ROOT / "sc" / "avatar" / "web" / "avatar.mjs").read_text(encoding="utf-8")
    load = src[src.index("async loadVrm("):]
    load = load[: load.index("\n  }\n")]
    assert "weighHair(vrm)" in load
    assert re.search(r"export const HAIR_GRAVITY = 0\.[3-9]", src)
