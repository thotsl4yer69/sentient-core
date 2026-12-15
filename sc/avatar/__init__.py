"""sc-avatar: the AIRI 3D avatar (VRM, lip sync) served on the LAN, talking through sc-core.

The AIRI web build (a static Vue app, built for the path ``/airi/``) is served as files.
Its chat and speech requests go to ``/airi/v1/...`` on the same origin, and this server
passes them to sc-core on loopback with one person's token added, so the page itself holds
no token and sc-core keeps its persona, memory and voice. Plain HTTP: browsers then treat
the page as an insecure context, which hides AudioWorklet (AIRI's lip sync), Web Locks and
the microphone. ``shim.js`` fills the first two in; the microphone stays off (talk to the
Orin's own speakerphone instead, or type).
"""
