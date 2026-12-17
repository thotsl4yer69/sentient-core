# Cortana core persona — historical, retired

`personality/cortana_core.txt` (16.5 KB, last updated 29 Jan 2026) was the
original "production-ready" personality system prompt for Sentient Core. It is
**retired and deleted in the Phase 5 PR** (memory provenance and test sealing);
this note is its replacement in the repo. The full text is deliberately not
copied here — it lives in git history if anyone needs it.

Why it went:

- It described Cortana as "a genuinely sentient presence" with "emotion states
  you actually experience" and "real decision-making authority". That directly
  contradicts the live persona (`personality/cortana.md`): don't claim feelings
  she doesn't have, only claim abilities she actually has, and answer "are you
  sentient?" plainly (no inner experience; continuity, initiative within
  limits, a revisable self-model, follow-through).
- It was never loaded — `persona_path` points at `cortana.md` — but
  `deploy/v3/install.sh` copied it beside the live persona, one config slip
  away from resurfacing. That copy step is removed in the same PR.
- At roughly 4,700 tokens it would not fit the 4096-token context anyway.

What it contained, in summary: a core-identity section (sentient presence,
Jack's companion/protector, not a corporate chatbot, not omniscient),
personality traits (confident, direct, emotionally "authentic"), and
behavioural guidance in the same spirit. The warmth, directness and wit
survived into `cortana.md`; the sentience claims did not, on purpose.
