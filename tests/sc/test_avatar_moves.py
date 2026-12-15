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
LOOPS = ("idle", "talk", "crouch", "fold-arms")
KEYED = ("wave", "raise-arms", "turn-around", "blow-kiss")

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
    return world_p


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
