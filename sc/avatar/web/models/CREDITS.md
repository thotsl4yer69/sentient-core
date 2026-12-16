# Models

## lillith.vrm (the default)
"Lillith - Alt Bane" (version "Bane Possessed") by ChaoticBlossoms, from VRoid Hub. Licence in the
file's VRM metadata: allowed for everyone; violent and sexual expression allowed; personal and
corporate commercial use allowed; modification allowed; redistribution allowed; credit unnecessary
(https://hub.vroid.com/license?allowed_to_use_user=everyone&characterization_allowed_user=everyone&corporate_commercial_use=allow&credit=unnecessary&modification=allow&personal_commercial_use=profit&redistribution=allow&sexual_expression=allow&version=1&violent_expression=allow).
Textures over 1024 px halved and the thumbnail shrunk by tools/vrma/vrm_light.py; nothing else changed.

## vita.vrm
"Vita", a VRoid Project sample model (VRoid Studio beta), from madjin/vrm-samples
(commit e16eb187100149a315ad92c3c9968f1d5baa6c7d, vroid/beta/Vita.vrm, sha256
f2bf78f28a24e2f75f5ca0b6c3b646654c394e4b03592dfaa0d0633ef0972b4d). Licence in the file's VRM
metadata: allowed for everyone, **CC0**. Textures over 1024 px halved and the thumbnail shrunk by
tools/vrma/vrm_light.py (13.7 MB -> 7.0 MB); nothing else changed.

## athena.glb (the old ATHENA avatar, selectable)
The "Athena" avatar of the old ATHENA screen on the Orin (`avatar-adult-20261003`, restored from the
2026-12-09 backup; sha256 0d9019168b2b340681e5b92ce19d43949a7a6d45fb10d83fd1331193512668cb).
Created with Blender and MPFB by the TalkingHead project (met4citizen/TalkingHead, commit
b3e277b3b46f88e557bf28a2c5612a5b04e075c3) and declared **CC0** by its author. ATHENA restyles it at
load time (outfit material, lighting, pose); the file is unchanged.

# Moves (../moves/*.vrma)
Retargeted from Quaternius's Universal Animation Library and Universal Animation Library 2
(Standard, CC0 1.0; https://quaternius.com) by tools/vrma/build_moves.mjs: idle, talk, jump, kneel,
crouch, sit, dance, nod, fold-arms, spell (the jump reassembled from Jump_Start, Jump_Loop and
Jump_Land with a real flight, and every move fitted to Lillith's skeleton by tools/vrma/motion.mjs).
Keyframed over the idle by tools/vrma/motion.mjs (CC0): wave, raise-arms, turn-around, blow-kiss.
