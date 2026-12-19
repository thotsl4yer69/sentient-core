"""OpenAI-compatible HTTP API for AIRI and sc-voice.

AIRI: Settings → Providers → Chat → "OpenAI Compatible", base URL
``http://<nanob>:8770/v1``, API key = that person's token. The token decides who
is talking. Client system prompts are ignored: the persona lives here.

sc-voice: same endpoint with a ``speaker``-scoped token plus extension fields
``sc_kind: "voice"``, ``sc_speaker`` and ``sc_participants``.

sc-feed: ``POST /v1/background/completions`` with a ``background``-scoped token.
The messages go to the model as given (no persona, no memory, nothing logged),
at the lowest priority: any voice or chat turn pre-empts it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.cors import CORSMiddleware

from sc.auth import AuthError, Principal, TokenStore, authenticate
from sc.brain import Brain, TurnRequest
from sc.config import Settings
from sc.llm import LLMCancelled, LLMError, LLMTimeout, LLMUnavailable
from sc.memory_gate import bind_origin
from sc.turns import Turn, TurnPreempted, TurnRejected

logger = logging.getLogger("sc.api")

MAX_BODY = 256 * 1024
MAX_MESSAGE_CHARS = 16000
MAX_MESSAGES = 60


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, kind: str = "invalid_request_error"):
        super().__init__(message)
        self.status, self.code, self.message, self.kind = status, code, message, kind

    def body(self) -> dict[str, Any]:
        return {"error": {"message": self.message, "type": self.kind, "code": self.code}}


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="ignore")
    role: str
    content: Any = None


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    model: str | None = None
    messages: list[ChatMessage] = Field(min_length=1)
    stream: bool = False
    user: str | None = None
    metadata: dict[str, Any] | None = None
    sc_kind: str | None = None
    sc_speaker: str | None = None
    sc_participants: list[str] | None = None
    sc_history: str | None = None   # "client": the messages sent are the whole conversation (ATHENA's New chat)
    sc_origin: str | None = None    # downgrade-only marking ("test"/"ha_assist"); bound to the
                                     # principal, never an upgrade (sc/memory_gate.py)


class BackgroundRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    messages: list[ChatMessage] = Field(min_length=1)
    max_tokens: int | None = Field(default=None, ge=1, le=4096)
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    # A JSON Schema; llama-server constrains the reply to it with a grammar.
    json_schema: dict[str, Any] | None = None


def _text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
                parts.append(part["text"])
            else:
                raise ApiError(400, "text_only", "Only text message content is supported.")
        return "\n".join(parts)
    raise ApiError(400, "text_only", "Only text message content is supported.")


def to_turn_request(body: ChatRequest, who: Principal, known_users: frozenset[str]) -> TurnRequest:
    if len(body.messages) > MAX_MESSAGES:
        raise ApiError(400, "too_many_messages", f"At most {MAX_MESSAGES} messages per request.")
    convo: list[dict[str, str]] = []
    for m in body.messages:
        if m.role not in ("system", "user", "assistant", "tool", "developer"):
            raise ApiError(400, "invalid_role", f"Unknown role {m.role!r}.")
        text = _text(m.content)
        if len(text) > MAX_MESSAGE_CHARS:
            raise ApiError(400, "message_too_large", f"A message is over {MAX_MESSAGE_CHARS} characters.")
        if m.role in ("user", "assistant") and text.strip():
            convo.append({"role": m.role, "content": text})
    if not convo or convo[-1]["role"] != "user":
        raise ApiError(400, "no_user_message", "The last message must be a user message.")

    meta = body.metadata or {}
    kind = body.sc_kind or meta.get("sc_kind") or "chat"
    if kind not in ("chat", "voice"):
        raise ApiError(400, "invalid_kind", "sc_kind must be 'chat' or 'voice'.")
    speaker_override = body.sc_speaker or meta.get("sc_speaker")
    if (kind == "voice" or speaker_override) and not who.can("speaker"):
        raise ApiError(403, "speaker_scope_required", "This token may only speak as its own user.", "permission_error")
    speaker = (speaker_override or who.user).strip().lower()
    participants = body.sc_participants or meta.get("sc_participants") or [speaker]
    if not isinstance(participants, list) or not all(isinstance(p, str) for p in participants):
        raise ApiError(400, "invalid_participants", "sc_participants must be a list of user names.")
    everyone = {p.strip().lower() for p in participants} | {speaker}
    allowed = known_users | {"guest"}
    unknown = everyone - allowed
    if unknown:
        raise ApiError(400, "unknown_participants", f"Unknown people: {sorted(unknown)}.")
    prior = convo[:-1]
    return TurnRequest(
        kind=kind,
        speaker=speaker,
        participants=tuple(sorted(everyone)),
        text=convo[-1]["content"],
        client_history=prior if (prior or (body.sc_history or meta.get("sc_history")) == "client") else None,
        # Origin is bound to the principal (Phase 5): the credential sets the
        # ceiling, a supplied sc_origin can only downgrade from it (test marking,
        # the Assist bridge), and garbage/import fail closed to "unknown".
        origin=bind_origin(body.sc_origin or meta.get("sc_origin"), who.scopes),
    )


def _status_for(exc: Exception) -> ApiError:
    if isinstance(exc, TurnRejected):
        return ApiError(429, "busy", "Cortana is busy with another reply. Try again shortly.", "rate_limit_error")
    if isinstance(exc, TurnPreempted):
        return ApiError(429, "preempted", "People kept needing the model; try again later.", "rate_limit_error")
    if isinstance(exc, LLMUnavailable):
        return ApiError(503, "llm_unavailable", "The local language model isn't running.", "server_error")
    if isinstance(exc, LLMTimeout):
        return ApiError(504, "llm_timeout", "The local language model took too long.", "server_error")
    if isinstance(exc, LLMError):
        return ApiError(502, "llm_error", "The local language model returned an error.", "server_error")
    return ApiError(500, "internal_error", "Internal error.", "server_error")


class ClientGone(Exception):
    """The HTTP client disconnected before the reply started."""


async def _until_first(request: Request, step: asyncio.Future, turn) -> Any:
    """Await ``step`` (the first delta, or a whole non-stream reply) but stop the
    turn as soon as the client goes away, so an abandoned turn (e.g. a
    barge-in while Cortana is still thinking) frees the model at once."""
    while True:
        done, _ = await asyncio.wait({step}, timeout=0.1)
        if done:
            return step.result()
        if await request.is_disconnected():
            turn.stop("client-gone")
            try:
                await step
            except (StopAsyncIteration, LLMCancelled, LLMError, TurnRejected, TurnPreempted):
                pass
            raise ClientGone


class _LazyPiper:
    """The Piper voice for /v1/audio/speech, loaded on first use (sc-core starts without it)."""

    def __init__(self, voice):
        self.voice = voice
        self._tts = None
        self._lock = asyncio.Lock()

    async def get(self):
        async with self._lock:
            if self._tts is None:
                from sc.voice.speech import PiperTTS

                self._tts = await asyncio.to_thread(PiperTTS, self.voice)
            return self._tts


def _wav(pcm: bytes, rate: int) -> bytes:
    import struct

    fmt = struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16)  # PCM, mono, 16-bit
    return b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVEfmt " + fmt + b"data" + struct.pack("<I", len(pcm)) + pcm


def create_app(settings: Settings, brain: Brain, tokens: TokenStore, *, speech=None) -> FastAPI:
    """``speech``: an object with ``async get()`` returning something with ``rate`` and
    ``async synth(text) -> int16 PCM bytes`` (tests inject one); by default Piper from settings.tts_voice."""
    app = FastAPI(title="Sentient Core", version="3", docs_url=None, redoc_url=None, openapi_url=None)
    if speech is None and settings.tts_voice:
        speech = _LazyPiper(settings.tts_voice)
    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(settings.cors_origins),
            allow_methods=["GET", "POST", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type"],
            expose_headers=["X-SC-Turn-Id"],
            max_age=600,
        )

    @app.exception_handler(ApiError)
    async def _api_error(_: Request, exc: ApiError):
        return JSONResponse(exc.body(), status_code=exc.status)

    @app.exception_handler(AuthError)
    async def _auth_error(_: Request, exc: AuthError):
        return JSONResponse(
            {"error": {"message": exc.message, "type": "authentication_error", "code": exc.code}},
            status_code=exc.status,
            headers={"WWW-Authenticate": "Bearer"},
        )

    def principal(request: Request) -> Principal:
        return authenticate(tokens, request.headers.get("authorization"))

    @app.get("/healthz")
    async def healthz(request: Request):
        health = await brain.health()
        code = 200 if health["status"] == "ok" else 503
        authed = False
        if request.headers.get("authorization"):
            principal(request)
            authed = True
        body = health if (authed or not settings.lan_exposed) else {"status": health["status"]}
        return JSONResponse(body, status_code=code)

    # ── Cortana's mind: what she knows about you, her notes, undo ─────────
    def _mind(request: Request):
        who = principal(request)
        if not who.can("chat"):
            raise ApiError(403, "chat_scope_required", "This token can't read memory.", "permission_error")
        loop = brain.mind_loop
        if loop is None:
            raise ApiError(404, "mind_disabled", "The mind is off on this server (mind = false).")
        return who, loop

    @app.get("/v1/mind")
    async def mind_view(request: Request):
        """Your own facts (what you'd see alone), plus her notes if you're the owner."""
        from sc.memory import Session

        who, loop = _mind(request)
        alone = Session("api", (who.user,), 0.0, 0.0)
        facts = await asyncio.to_thread(loop.facts.visible, alone, limit=200)
        body: dict[str, Any] = {
            "stats": await asyncio.to_thread(loop.stats),
            "facts": [{"id": f.id, "subject": f.subject, "text": f.text, "ts": f.ts,
                       "origin": getattr(f, "origin", "unknown"),
                       "heard_by": list(f.participants)} for f in facts],
            "last_run": loop.last_run,
            "dropped_ungrounded_facts": loop.ungrounded,
        }
        if who.user == settings.mind_owner:
            versions = await asyncio.to_thread(loop.facts.block_versions, "self", 10)
            body["self_notes"] = [{"version": b.version, "text": b.text, "ts": b.ts, "reason": b.reason}
                                  for b in versions]
            if loop.learn is not None:
                lessons = await asyncio.to_thread(loop.learn.lessons, who.user)
                body["lessons"] = [{"id": x.id, "text": x.text, "applies": x.applies, "ts": x.ts, "uses": x.uses,
                                    "last_used": x.last_used, "pinned": x.pinned} for x in lessons]
        if loop.learn is not None:
            eps = await asyncio.to_thread(loop.learn.episodes, alone, 30)
            body["episodes"] = [{"id": e.id, "summary": e.summary, "started": e.started, "ended": e.ended,
                                 "with": list(e.participants)} for e in eps]
        return body

    def _lesson(who, loop, lesson_id: int):
        if loop.learn is None:
            raise ApiError(404, "learn_disabled", "Learning is off on this server (learn = false).")
        if who.user != settings.mind_owner or loop.learn.lesson_owner(lesson_id) != who.user:
            raise ApiError(404, "no_such_lesson", "No lesson with that id that's yours.")

    def _work(request: Request):
        who = principal(request)
        if not who.can("chat"):
            raise ApiError(403, "chat_scope_required", "This token can't read notes.", "permission_error")
        if getattr(brain, "work", None) is None:
            raise ApiError(404, "work_disabled", "The harness workspace is off on this server (work = false).")
        return who, brain.work

    @app.get("/v1/work")
    async def work_view(request: Request):
        """Your timers and notes, her skills (owner only) and the background job queue (owner only)."""
        from sc.memory import Session

        who, work = _work(request)
        alone = Session("api", (who.user,), 0.0, 0.0)
        body: dict[str, Any] = {
            "stats": await asyncio.to_thread(work.stats),
            "timers": [{"id": t.id, "label": t.label, "due": t.due} for t in await asyncio.to_thread(work.timers, alone)],
            "notes": [{"id": n.id, "text": n.text, "ts": n.ts, "source": n.source,
                       "origin": getattr(n, "origin", "unknown")}
                      for n in await asyncio.to_thread(work.recent_notes, alone, k=50)],
            "library": brain.knowledge.describe() if brain.knowledge is not None else "off",
        }
        if who.user == settings.mind_owner:
            body["skills"] = [{"id": k.id, "name": k.name, "applies": k.applies, "steps": k.steps,
                               "tools": list(k.tools), "uses": k.uses, "wins": k.wins}
                              for k in await asyncio.to_thread(work.skills)]
            body["jobs"] = await asyncio.to_thread(work.jobs, limit=30)
        return body

    @app.post("/v1/work/skills/{skill_id}/forget")
    async def work_forget_skill(skill_id: int, request: Request):
        who, work = _work(request)
        if who.user != settings.mind_owner:
            raise ApiError(404, "no_such_skill", "Only the owner can change her skills.")
        return {"skill": skill_id, "changed": bool(await asyncio.to_thread(work.delete_skill, skill_id))}

    @app.post("/v1/work/notes/{note_id}/forget")
    async def work_forget_note(note_id: int, request: Request):
        from sc.memory import Session

        who, work = _work(request)
        mine = {n.id for n in await asyncio.to_thread(work.recent_notes, Session("api", (who.user,), 0.0, 0.0), k=500)}
        if note_id not in mine:
            raise ApiError(404, "no_such_note", "No note with that id that's yours.")
        return {"note": note_id, "changed": bool(await asyncio.to_thread(work.delete_note, note_id))}

    @app.post("/v1/mind/lessons/{lesson_id}/{action}")
    async def mind_lesson(lesson_id: int, action: str, request: Request):
        """forget | restore | pin | unpin one of her lessons (owner only)."""
        who, loop = _mind(request)
        _lesson(who, loop, lesson_id)
        fn = {"forget": lambda: loop.learn.retire_lesson(lesson_id),
              "restore": lambda: loop.learn.restore_lesson(lesson_id),
              "pin": lambda: loop.learn.pin_lesson(lesson_id, True),
              "unpin": lambda: loop.learn.pin_lesson(lesson_id, False)}.get(action)
        if fn is None:
            raise ApiError(404, "no_such_action", "Use forget, restore, pin or unpin.")
        changed = await asyncio.to_thread(fn)
        return {"lesson": lesson_id, "action": action, "changed": bool(changed)}

    @app.post("/v1/mind/facts/{fact_id}/forget")
    async def mind_forget(fact_id: int, request: Request):
        from sc.memory import Session

        who, loop = _mind(request)
        alone = Session("api", (who.user,), 0.0, 0.0)
        mine = {f.id for f in await asyncio.to_thread(loop.facts.visible, alone, limit=10000)}
        if fact_id not in mine:
            raise ApiError(404, "no_such_fact", "No current fact with that id that you can see.")
        await asyncio.to_thread(loop.facts.retire, [fact_id])
        return {"forgot": fact_id}

    @app.post("/v1/mind/facts/{fact_id}/restore")
    async def mind_restore(fact_id: int, request: Request):
        who, loop = _mind(request)
        chain = await asyncio.to_thread(loop.facts.history, fact_id)
        if not chain or chain[-1]["id"] != fact_id:
            raise ApiError(404, "no_such_fact", "No fact with that id.")
        with loop.facts.store._lock:
            row = loop.facts.store._db.execute("SELECT participants FROM facts WHERE id=?", (fact_id,)).fetchone()
        if row is None or who.user not in json.loads(row[0]):
            raise ApiError(404, "no_such_fact", "No fact with that id that you heard.")
        ok = await asyncio.to_thread(loop.facts.restore, fact_id)
        return {"restored": fact_id if ok else None}

    @app.post("/v1/mind/self/rollback/{version}")
    async def mind_rollback(version: int, request: Request):
        who, loop = _mind(request)
        if who.user != settings.mind_owner:
            raise ApiError(403, "owner_only", "Only the owner can change her notes.", "permission_error")
        new = await asyncio.to_thread(loop.facts.rollback_block, "self", version)
        if new is None:
            raise ApiError(404, "no_such_version", "No such version of her notes.")
        return {"self_notes_version": new, "copied_from": version}

    @app.get("/v1/models")
    async def models(request: Request):
        principal(request)
        return {"object": "list", "data": [{"id": settings.assistant_name.lower(), "object": "model",
                                            "created": 0, "owned_by": "sentient-core"}]}

    @app.post("/v1/audio/speech")
    async def audio_speech(request: Request):
        who = principal(request)
        if not (who.can("chat") or who.can("speaker")):
            raise ApiError(403, "chat_scope_required", "This token can't use speech.", "permission_error")
        if speech is None:
            raise ApiError(404, "speech_disabled", "Speech is not configured on this server (tts_voice).")
        raw = await request.body()
        if len(raw) > MAX_BODY:
            raise ApiError(413, "body_too_large", "Request body too large.")
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            raise ApiError(400, "invalid_body", "Body must be JSON.") from None
        text = str(body.get("input") or "").strip() if isinstance(body, dict) else ""
        if not text:
            raise ApiError(400, "invalid_body", "input is required.")
        if len(text) > settings.tts_max_chars:
            raise ApiError(400, "input_too_long", f"input is limited to {settings.tts_max_chars} characters.")
        tts = await speech.get()
        pcm = await tts.synth(text)
        if body.get("response_format") == "pcm":
            return Response(pcm, media_type="audio/pcm", headers={"X-Sample-Rate": str(tts.rate)})
        # Other formats (mp3, opus, ...) get WAV: every browser decodes it, and no encoder is needed.
        return Response(_wav(pcm, tts.rate), media_type="audio/wav")

    @app.post("/v1/turns/{turn_id}/cancel")
    async def cancel(turn_id: str, request: Request):
        who = principal(request)
        turn = brain.engine.get(turn_id)
        if turn is None:
            raise ApiError(404, "unknown_turn", "No such turn.")
        if turn.user != who.user and not (who.can("speaker") or who.can("admin")):
            raise ApiError(403, "not_your_turn", "You can only cancel your own turns.", "permission_error")
        return {"cancelled": brain.engine.cancel(turn_id, "client"), "turn_id": turn_id}

    @app.post("/v1/background/completions")
    async def background(request: Request):
        who = principal(request)
        if not who.can("background"):
            raise ApiError(403, "background_scope_required", "This token can't run background work.",
                           "permission_error")
        raw = await request.body()
        if len(raw) > MAX_BODY:
            raise ApiError(413, "body_too_large", "Request body too large.")
        try:
            body = BackgroundRequest.model_validate_json(raw)
        except ValueError as exc:
            raise ApiError(400, "invalid_body", f"Invalid request body: {str(exc)[:200]}") from None
        if len(body.messages) > MAX_MESSAGES:
            raise ApiError(400, "too_many_messages", f"At most {MAX_MESSAGES} messages per request.")
        messages: list[dict[str, str]] = []
        for m in body.messages:
            if m.role not in ("system", "user", "assistant"):
                raise ApiError(400, "invalid_role", f"Unknown role {m.role!r}.")
            text = _text(m.content)
            if len(text) > MAX_MESSAGE_CHARS:
                raise ApiError(400, "message_too_large", f"A message is over {MAX_MESSAGE_CHARS} characters.")
            messages.append({"role": m.role, "content": text})
        if messages[-1]["role"] != "user" or not messages[-1]["content"].strip():
            raise ApiError(400, "no_user_message", "The last message must be a non-empty user message.")
        extra = None
        if body.json_schema is not None:
            extra = {"response_format": {"type": "json_schema",
                                         "json_schema": {"name": "reply", "schema": body.json_schema}}}
        turn = Turn(kind="background", user=who.user)
        job = asyncio.ensure_future(brain.background(turn, messages, max_tokens=body.max_tokens,
                                                     temperature=body.temperature, extra=extra))
        try:
            text = await _until_first(request, job, turn)
        except ClientGone:
            return Response(status_code=499)
        except (TurnRejected, TurnPreempted, LLMError) as exc:
            raise _status_for(exc) from None
        except LLMCancelled:
            raise ApiError(409, "cancelled", "The turn was cancelled.") from None
        return JSONResponse(
            {"text": text, "turn_id": turn.id, "tokens": turn.stats.tokens,
             "first_token_s": turn.stats.first_token_s, "finish_reason": turn.stats.finish_reason},
            headers={"X-SC-Turn-Id": turn.id},
        )

    @app.post("/v1/chat/completions")
    async def chat(request: Request):
        who = principal(request)
        if not (who.can("chat") or who.can("speaker")):
            raise ApiError(403, "chat_scope_required", "This token can't chat.", "permission_error")
        length = request.headers.get("content-length")
        if length is not None and int(length) > MAX_BODY:
            raise ApiError(413, "body_too_large", "Request body too large.")
        raw = await request.body()
        if len(raw) > MAX_BODY:
            raise ApiError(413, "body_too_large", "Request body too large.")
        try:
            body = ChatRequest.model_validate_json(raw)
        except ValueError as exc:
            raise ApiError(400, "invalid_body", f"Invalid request body: {str(exc)[:200]}") from None
        req = to_turn_request(body, who, tokens.users)
        model_id = settings.assistant_name.lower()
        created = int(time.time())
        completion_id = "chatcmpl-" + uuid.uuid4().hex[:24]

        try:
            prepared = await brain.prepare(req)
        except ValueError as exc:
            raise ApiError(400, "invalid_message", str(exc)) from None
        turn = prepared[0]

        if not body.stream:
            async def collect():
                last = None
                async for _, last in brain.respond(req, prepared):
                    pass
                return last

            try:
                result = await _until_first(request, asyncio.ensure_future(collect()), turn)
            except ClientGone:
                return Response(status_code=499)
            except (TurnRejected, LLMError) as exc:
                raise _status_for(exc) from None
            assert result is not None
            if result.error in {"cancelled", "preempted"} and not result.text:
                raise ApiError(409, result.error, "The turn was interrupted before it replied.")
            return JSONResponse(
                {
                    "id": completion_id, "object": "chat.completion", "created": created, "model": model_id,
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": result.text},
                                 "finish_reason": "stop" if not result.error else "length"}],
                    "usage": {"completion_tokens": result.turn.stats.tokens},
                    "sc": {"turn_id": result.turn.id, "session_id": result.session.id,
                           "recalled": result.recalled, "error": result.error},
                },
                headers={"X-SC-Turn-Id": result.turn.id},
            )

        # Streaming: start the turn first so a refusal before any text is a
        # proper HTTP error, not a broken stream.
        stream = brain.respond(req, prepared)
        try:
            first = await _until_first(request, asyncio.ensure_future(stream.__anext__()), turn)
        except StopAsyncIteration:
            first = None
        except ClientGone:
            await stream.aclose()
            return Response(status_code=499)
        except (TurnRejected, LLMError) as exc:
            await stream.aclose()
            raise _status_for(exc) from None

        def chunk(delta: dict[str, str], finish: str | None) -> bytes:
            payload = {"id": completion_id, "object": "chat.completion.chunk", "created": created,
                       "model": model_id, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
            return b"data: " + json.dumps(payload, ensure_ascii=False).encode() + b"\n\n"

        async def events():
            result = first[1] if first else None
            try:
                yield chunk({"role": "assistant"}, None)
                if first is not None:
                    yield chunk({"content": first[0]}, None)
                async for delta, result in stream:
                    yield chunk({"content": delta}, None)
                finish = "stop" if (result is None or not result.error) else "length"
                yield chunk({}, finish)
            except (TurnRejected, LLMError) as exc:
                err = _status_for(exc)
                yield b"data: " + json.dumps(err.body()).encode() + b"\n\n"
            finally:
                await stream.aclose()
            yield b"data: [DONE]\n\n"

        turn_id = turn.id
        return StreamingResponse(
            events(), media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-SC-Turn-Id": turn_id, "X-Accel-Buffering": "no"},
        )

    return app
