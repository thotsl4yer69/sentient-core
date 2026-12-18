"""One conversational turn, end to end: who's speaking, which session, what to
remember, what to recall, the prompt, the model stream, and the log."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

from sc import media
from sc.config import Settings
from sc.context import MARGIN, fit
from sc.home import Command, HomeControl, Miss, parse_presence_question, whos_home_answer
from sc.home import parse as parse_house
from sc.llm import LLMCancelled, LLMClient, LLMError, LLMTimeout, LLMUnavailable
from sc.memory import MemoryStore, Session, is_small_talk, people
from sc.memory_gate import abstained, accept, mentions, personal_question, subject_words, unknown_block
from sc.modelswap import SwapManager
from sc.persona import Capabilities, build_messages, history_from_log, load_persona
from sc.requests import RequestService
from sc.requests import parse as parse_request
from sc.requests import parse_status as parse_request_status
from sc.selfmodel import earlier_today_block, log_action, parse_follow_up, wants_working_on, working_on_note
from sc.speak import SCRIPT as SPEAK_SCRIPT
from sc.speak import Speaker
from sc.speak import parse as parse_speak
from sc.tasks import Registry, TaskContext, available_tasks, parse_new_task
from sc.turns import Limits, Turn, TurnEngine, TurnPreempted, TurnRejected

logger = logging.getLogger("sc.brain")

# What a voice turn says when it can't produce a real reply. sc-voice speaks
# whatever text comes back, so a failure is never silence.
VOICE_FALLBACK = {
    "rejected": "Sorry, I missed that. Say it again?",
    "llm_timeout": "Sorry, that took me too long. Try me again.",
    "llm_unavailable": "My language model isn't running right now.",
    "llm_error": "Something went wrong while I was thinking. Try again.",
}


@dataclass
class TurnRequest:
    kind: str                       # "voice" or "chat"
    speaker: str                    # who said the latest message
    participants: tuple[str, ...]   # everyone present (includes speaker)
    text: str                       # the latest user message
    client_history: list[dict[str, str]] | None = None  # prior turns if the client keeps them
    origin: str = "owner"           # where the turn came from; "test" turns are never logged or remembered


@dataclass
class TurnResult:
    turn: Turn
    session: Session
    recalled: int
    reply: list[str] = field(default_factory=list)
    error: str | None = None

    @property
    def text(self) -> str:
        return "".join(self.reply)


class Brain:
    def __init__(self, settings: Settings, store: MemoryStore, llm: LLMClient, *, voice_enabled: bool = False,
                 home: HomeControl | None = None, senses=None, media_tools: media.MediaTools | None = None):
        self.settings = settings
        self.store = store
        self.llm = llm
        self.persona = load_persona(settings.persona_path)
        self.voice_enabled = voice_enabled
        self.home = home
        self.senses = senses  # sc.senses.Senses: camera detections and radio, as prompt text
        self.media = media_tools  # sc.media.MediaTools: Spotify, TV apps, Jellyfin, the Samsung
        self.speaker = Speaker(settings)  # sc.speak: speak through any speaker, with guardrails
        # sc.requests: download movie/TV with confirm + watch. sc.core attaches the
        # workspace, bus and home catalog once they exist; until then it says so.
        self.requests = RequestService(settings, speaker=self.speaker, media_tools=media_tools)
        # sc.tasks: the generic task registry — definition, tier, who and
        # capability source for speak, request_media, house scenes and the
        # Phase 3 tasks. Bad task config is a startup error (ValueError).
        self.tasks = Registry(settings)
        # sc.modelswap (Phase 9): role borrows swap the resident model via the
        # picker and back after idle; never while a turn is generating (a task
        # borrow is the designed exception — generation is paused on its result).
        self.swap = SwapManager(settings,
                                turn_active=lambda: self.engine.active() is not None)
        self._db_check: tuple[float, bool] = (0.0, True)
        # Set by sc.core after construction (both optional): sc.mind.Mind and sc.agency.Agency.
        self.mind = None
        self.agency = None
        self.mind_loop = None  # the Mind whose loop runs (also when its prompt blocks are off)
        # Set by sc.core (all optional): the agent loop, its workspace, offline knowledge and the bus.
        self.harness = None
        self.work = None
        self.knowledge = None
        self.bus = None
        self.clock = time.time  # the eval suite pins this so time answers can be checked
        # Test turns (sc/memory_gate.py) keep their context here, in RAM only, never in the database.
        self._scratch: dict[str, list[dict[str, str]]] = {}
        self.ungrounded = 0      # replies that answered a personal question nothing stored answers
        self.engine = TurnEngine(
            llm,
            {
                "voice": Limits(settings.voice_queue_s, settings.voice_first_token_s,
                                settings.voice_total_s, settings.voice_max_tokens),
                "chat": Limits(settings.chat_queue_s, settings.chat_first_token_s,
                               settings.chat_total_s, settings.chat_max_tokens),
                "background": Limits(settings.background_queue_s, settings.background_first_token_s,
                                     settings.background_total_s, settings.background_max_tokens),
            },
            temperature=settings.temperature,
            background_retries=settings.background_retries,
        )

    async def prepare(self, req: TurnRequest) -> tuple[Turn, Session, list[dict[str, str]], int]:
        speaker = people([req.speaker])[0]
        participants = people(list(req.participants) + [speaker])
        text = req.text.strip()
        if not text:
            raise ValueError("empty message")
        now = self.clock()
        session = await asyncio.to_thread(
            self.store.open_session, participants, idle_s=self.settings.session_idle_s, now=now
        )
        memories = [] if is_small_talk(text) else await asyncio.to_thread(
            self.store.recall, session, text,
            k=self.settings.memory_top_k, min_score=self.settings.memory_min_score,
        )
        if req.client_history is not None:
            history = [m for m in req.client_history if m.get("role") in ("user", "assistant")]
            history = history[-2 * self.settings.history_turns:]
        else:
            log = await asyncio.to_thread(self.store.history, session, self.settings.history_turns)
            history = history_from_log(log, session)
            if not accept(req.origin):
                history = (history + self._scratch.get(session.id, []))[-2 * self.settings.history_turns:]
        user_line = f"{speaker.capitalize()}: {text}" if len(participants) > 1 else text
        # Presence in "Right now" (Phase 6): one line, household data — shown
        # only when everyone in the conversation is the owner or household,
        # the same all-participants rule memories use. A guest in the talk
        # means no presence line at all, not a redacted one she might fill in.
        # Occupancy in the house block follows the same rule.
        presence_visible = all(self.tasks.role(p) in ("owner", "household")
                               for p in participants)
        house = self.home.describe(
            {t.name for t in self.tasks.tasks if self.tasks.enabled(t)},
            include_occupancy=presence_visible,
        ) if self.home is not None else None
        presence_line = None
        presence_known: bool | None = None
        if self.home is not None and presence_visible:
            presence_line = self.home.presence_line(
                now, debounce_s=self.settings.presence_debounce_s,
                stale_s=self.settings.presence_stale_s)
            last = self.home.last_catalog
            presence_known = bool(last is not None and last.presence_detail)
        # Senses compaction (Phase 6): one quiet line normally, full detail
        # on a recent detection or when the turn asks about cameras/radio.
        seen = None
        if self.senses is not None:
            from sc.senses import wants_detail as senses_wants_detail

            seen = self.senses.describe(detail=senses_wants_detail(text))
        # A live pending confirmation (sc/requests.py) resolves before any other
        # parsing: "yes" after "Add Dune: Part Two (2024)?" is that yes, not small
        # talk, and any other turn from the same person cancels it first. Test and
        # unknown origins never resolve or start a download (origin fails closed).
        pending_note = None
        play_query = ""
        if accept(req.origin):
            try:
                task_outcome = await self.tasks.handle_pending_turn(
                    text, self._task_context(speaker, req.kind, now=now,
                                             origin=req.origin, intent=text))
            except Exception:  # a task bug must never cost the reply
                logger.exception("task pending-action resolution failed")
                self._log_rule(speaker, text, "Pending confirmation resolution failed; "
                                              "nothing was done.", origin=req.origin,
                               task="pending")
                task_outcome = None
            if task_outcome is not None:
                pending_note = task_outcome.note
                play_query = task_outcome.play_query
            else:
                try:
                    outcome = await self.requests.handle_turn(text, speaker, now=now)
                except Exception:  # a request bug must never cost the reply
                    logger.exception("pending-action resolution failed")
                    self._log_rule(speaker, text, "Pending download confirmation "
                                                  "resolution failed; nothing was "
                                                  "downloaded.", origin=req.origin,
                                   task="request_media")
                    outcome = None
                if outcome is not None:
                    pending_note = outcome.note
                    play_query = outcome.play_query
        forgot = await self._forget(session, speaker, text) if pending_note is None else None
        note = pending_note
        if note is None and forgot is None:
            note = await self._house_command(text, speaker, req.kind, origin=req.origin,
                                             participants=participants)
        if play_query and self.media is None:
            note = (f"You already have {play_query} in Jellyfin, but media playback isn't "
                    "set up for me, so I can't put it on the TV.")
            self._log_rule(speaker, f"play {play_query}", note, origin=req.origin,
                           task="jellyfin")
        elif play_query:
            wait = self.settings.home_wait_voice_s if req.kind == "voice" else self.settings.home_wait_chat_s
            note = await self._media(media.ToolCall("jellyfin", play_query,
                                                    "media_player.mami_minutes_tv",
                                                    f"play {play_query} from Jellyfin"), speaker, wait,
                                     intent=f"play {play_query}")
        just_now = None
        if note and note.startswith(("From your actions log", "Your actions log")):
            just_now = ("## Why you did that\n" + note + "\nAnswer their question from that record, "
                        "plainly and briefly. Don't quote this note.")
        elif note and note.startswith("From your open loops"):
            just_now = ("## What you are working on\n" + note + "\nAnswer their question from "
                        "that record, plainly and briefly. Don't quote this note.")
        elif note and note.startswith("From presence:"):
            just_now = ("## Who is home\n" + note + "\nAnswer their question from that, plainly. "
                        "Don't add anyone, don't guess beyond it, and don't quote this note.")
        elif note:
            just_now = ("## Just now in the house\n" + note + "\nTell them in one short sentence what happened, "
                        "as a fact. Don't offer to try, don't promise anything else, and don't quote this note.")
        elif forgot:
            just_now = "## Just now in your memory\n" + forgot
        run = None
        found = None
        if note is None and forgot is None and self.harness is not None:
            kinds = self.harness.wanted(text)
            if kinds:
                try:
                    run = await self.harness.run(text, speaker, session, req.kind, history, kinds,
                                                 origin=req.origin)
                    from sc.harness import found_block

                    found = found_block(run)
                except Exception:  # the tools must never cost the reply
                    logger.exception("agent loop failed")
        talk = None
        if self.work is not None and req.client_history is None:
            try:
                got = await asyncio.to_thread(self.work.summary, session.id)
                if got:
                    talk = "## Earlier in this talk (summary)\n" + got[1]
            except Exception:
                logger.exception("talk summary failed")
        # Earlier today (Phase 7): compact actions block, owner-alone turns
        # only — the owner sees every action, so anyone else in the talk
        # means no block at all. Trimmed first under prompt pressure.
        earlier = None
        owner = (getattr(self.settings, "heartbeat_owner", "") or
                 self.settings.mind_owner).lower()
        if accept(req.origin) and participants == (owner,):
            earlier = earlier_today_block(self.work, owner=owner,
                                          tz=ZoneInfo(self.settings.timezone), now=now)
        mind_blocks: list[str] = []
        if self.mind is not None:
            try:
                mind_blocks = await asyncio.to_thread(self.mind.prompt_blocks, session, text, req.kind)
            except Exception:  # the mind must never cost the reply
                logger.exception("mind blocks failed")
        unknown = None
        if personal_question(text) and forgot is None and note is None:
            unknown = await self._unknown(session, speaker, text, memories, run, history)
            if (unknown is None and found and run is not None and run.steps
                    and {st.tool for st in run.steps} <= {"recall"} and not run.ok_steps
                    and self._said_before(text, memories, history)):
                # The notes search missed, but what she remembers or what was said earlier in this talk
                # answers it and sits in the prompt: "found nothing" would only talk her out of it.
                found = None
        if run is not None:
            logger.info("harness: kinds=%s ended=%s why=%s steps=%s prompt_note=%s", run.kinds, run.ended, run.why,
                        [(st.tool, st.result.ok) for st in run.steps], "kept" if found else "none")
        tools = ()
        if self.harness is not None and self.settings.agent:
            tools = tuple(t.name for t in self.harness.tool_names(session, speaker, req.kind))
        max_tokens = self.settings.voice_max_tokens if req.kind == "voice" else self.settings.chat_max_tokens
        fitted = fit(fixed_chars=len(self.persona) + 900 + len(user_line), history=history,
                     context=[house, seen, talk, earlier, *mind_blocks, just_now, found, unknown],
                     memories=memories,
                     budget_tokens=self.settings.llm_ctx - max_tokens - MARGIN)
        if any(fitted.dropped.values()):
            logger.info("prompt trimmed to fit %d tokens: %s", self.settings.llm_ctx, fitted.dropped)
        task_can, task_cannot = self.tasks.capability_lines(
            speaker, available_tasks(self._task_context(speaker, req.kind, now=now)))
        if house is None:   # no house at all: the generic cannot line covers it
            task_cannot = [c for c in task_cannot if not c.startswith("speak through")]
        messages = build_messages(
            persona=self.persona,
            assistant_name=self.settings.assistant_name,
            capabilities=Capabilities(voice=self.voice_enabled, home=house is not None, senses=seen is not None,
                                      speak=self._can_speak(), requests=self.requests.configured_any(),
                                      presence=presence_known,
                                      tools=tools, tasks=tuple(task_can),
                                      tasks_cannot=tuple(task_cannot)),
            session=session,
            speaker=speaker,
            kind=req.kind,
            memories=fitted.memories,
            history=fitted.history,
            user_text=user_line,
            timezone=self.settings.timezone,
            now=now,
            context=fitted.context,
            presence=presence_line,
        )
        turn = Turn(kind=req.kind, user=speaker)
        turn.agent = run
        turn.unknown = unknown is not None
        # Log and remember after recall, so this message can't recall itself. Test turns write nothing:
        # their line is kept in RAM for the rest of the session only.
        if accept(req.origin):
            await asyncio.to_thread(self.store.log, session, "user", speaker, text, turn_id=turn.id, now=now,
                                    origin=req.origin)
            acted = run is not None and any(st.result.ok and st.tool in ("house_do", "timer", "note", "later", "speak",
                                            "shopping_add", "bins_reminder", "tapline_routine")
                                            for st in run.steps)
            if note is None and forgot is None and not acted:  # commands and "forget" aren't facts about anyone
                await asyncio.to_thread(self.store.remember, session, speaker, text, now=now, origin=req.origin)
        else:
            self._keep_scratch(session.id, "user", user_line)
        return turn, session, messages, len(fitted.memories)

    def _keep_scratch(self, session_id: str, role: str, content: str) -> None:
        lines = self._scratch.setdefault(session_id, [])
        lines.append({"role": role, "content": content})
        del lines[:-2 * self.settings.history_turns]
        while len(self._scratch) > 32:  # a test run that never ends can't grow this without bound
            self._scratch.pop(next(iter(self._scratch)))

    @staticmethod
    def _told(memories: list, history: list | None) -> list[str]:
        """What she remembers plus what people said earlier in this talk. Her own replies and questions
        don't count: her replies could be made up, and asking isn't telling."""
        told = [m.text for m in memories]
        for h in history or []:
            said = str(h.get("content", "")) if isinstance(h, dict) else ""
            if h.get("role") == "user" and said and not said.rstrip().endswith("?") and not personal_question(said):
                told.append(said)
        return told

    def _said_before(self, text: str, memories: list, history: list | None) -> bool:
        about = subject_words(text)
        return any(mentions(t, about) for t in self._told(memories, history))

    async def _unknown(self, session: Session, speaker: str, text: str, memories: list, run,
                       history: list | None = None) -> str | None:
        """The memory gate for a question about the speaker's own life: None when something stored, or
        something people said earlier in this conversation, talks about what's asked; otherwise the note
        that tells her to say she doesn't know. Her own earlier replies don't count (they could be
        made up), and neither do earlier questions (asking isn't telling)."""
        about = subject_words(text)
        found = self._told(memories, history)
        if run is not None:
            found += [st.result.text for st in run.steps if st.result.ok and st.tool in ("recall", "note")]
        if self.mind is not None:
            try:
                facts = await asyncio.to_thread(self.mind.facts.recall, session, text, k=4,
                                                min_score=self.settings.mind_facts_min_score)
                found += [f.text for f in facts]
            except Exception:  # the gate must never cost the reply
                logger.exception("memory gate: fact recall failed")
        if any(mentions(f, about) for f in found):
            return None
        logger.info("memory gate: nothing stored answers %r (about %s)", text[:80], sorted(about) or "-")
        return unknown_block(speaker)

    def _can_speak(self) -> bool:
        catalog = self.home.catalog if self.home is not None else None
        speak_task = self.tasks.get("speak")
        return bool(self.speaker.enabled and catalog is not None
                    and speak_task is not None and self.tasks.enabled(speak_task)
                    and any(i.id == SPEAK_SCRIPT for i in catalog.of("script")))

    def _task_context(self, speaker: str, kind: str, *, now: float | None = None,
                      source: str = "dictated", volume: float | None = None,
                      media_request=None, origin: str = "owner",
                      intent: str = "") -> TaskContext:
        wait = self.settings.home_wait_voice_s if kind == "voice" else self.settings.home_wait_chat_s
        return TaskContext(person=speaker, settings=self.settings, home=self.home,
                           speaker=self.speaker, requests=self.requests, work=self.work,
                           wait=wait, now=self.clock() if now is None else now,
                           source=source, volume=volume, media_request=media_request,
                           origin=origin, intent=intent, swap=getattr(self, "swap", None), llm=getattr(self, "llm", None),
                           remember=self._remember_observation)

    def _remember_observation(self, text: str) -> None:
        """A vision observation into the record (Phase 9): an actions-log row
        she can answer "what did you see" from, provenance-sealed like the rest."""
        log_action(self.work, actor="task", person=self.tasks.owner, intent="look_at_camera",
                   task="look_at_camera", result=text, now=self.clock(),
                   settings=self.settings)

    def _log_rule(self, speaker: str, intent: str, result: str, *, origin: str,
                  task: str = "", entity: str = "") -> None:
        """One actions row for a rules-path command outcome the task registry
        did not already log (actor ``rule``, Phase 7): house/media commands,
        misses, refusals and parser failures included."""
        log_action(self.work, actor="rule", person=speaker, intent=intent, task=task,
                   entity=entity, result=result, now=self.clock(), origin=origin,
                   settings=self.settings)

    async def _house_command(self, text: str, speaker: str, kind: str, *, origin: str = "owner",
                             participants: tuple[str, ...] = ()) -> str | None:
        """Run a house, speak, download or media command found in the message; the note
        tells the model what really happened. Speak rules go first ("tell the lounge play
        music" is a message, not a music request), then download requests ("download
        Dune" must never reach the play rules), then media, then the house rules, then
        (for requests that clearly want media but matched nothing) the model picks a
        media tool, which may hand back a download request."""
        wait = self.settings.home_wait_voice_s if kind == "voice" else self.settings.home_wait_chat_s
        # "Why did you do that?" / "what have you done today?" — answered by rules
        # from the actions log (sc/agency.py, sc/workspace.py), never invented.
        try:
            from sc.agency import explain_actions, wants_why

            if accept(origin) and wants_why(text):
                owner = (getattr(self.settings, "heartbeat_owner", "") or
                         self.settings.mind_owner).lower()
                note = explain_actions(self.work, speaker.lower(), owner=owner,
                                       tz=ZoneInfo(self.settings.timezone), now=self.clock(),
                                       today_only="today" in text.lower())
                if note is not None:
                    return note
        except Exception:  # the log must never cost the reply
            logger.exception("why-answer failed")
        # "Who's home?" / "is Jack home?" — answered by rules from catalog
        # presence (Phase 6), honest unknown when it isn't published, never
        # guessed from House Mode. Presence is household data: a guest in the
        # conversation (anyone-tier participant) gets a plain refusal.
        try:
            last = self.home.last_catalog if self.home is not None else None
            known = set(last.presence_detail) if last is not None else set()
            known.add(self.tasks.owner)
            asked = parse_presence_question(text, known=known)
            if asked is not None:
                everyone = participants or (speaker,)
                if not all(self.tasks.role(p) in ("owner", "household") for p in everyone):
                    return ("From presence: I don't share who's home outside the household, "
                            "so I can't answer that here.")
                return "From presence: " + whos_home_answer(
                    last, self.clock(), name=asked,
                    debounce_s=self.settings.presence_debounce_s,
                    stale_s=self.settings.presence_stale_s)
        except Exception:  # presence must never cost the reply
            logger.exception("who's-home answer failed")
        # "What are you working on?" — from the open loops, privacy-scoped.
        try:
            if accept(origin) and wants_working_on(text):
                owner = (getattr(self.settings, "heartbeat_owner", "") or
                         self.settings.mind_owner).lower()
                note = working_on_note(self.work, speaker.lower(), owner=owner,
                                       tz=ZoneInfo(self.settings.timezone),
                                       now=self.clock())
                if note is not None:
                    return note
        except Exception:
            logger.exception("working-on answer failed")
        # Explicit untimed promise: "remind me about the bins" / "follow up
        # on the quote" becomes an open loop due tomorrow (timed reminders
        # fall through to the timer tool, which actually rings).
        follow_up = parse_follow_up(text) if accept(origin) else None
        if follow_up is not None and self.work is not None:
            try:
                self.work.add_open_loop("promise", speaker, follow_up,
                                        due=self.clock() + 86400, now=self.clock())
                note = (f"Noted: I'll follow up on {follow_up} tomorrow, and it's on "
                        "my open-loops list until then.")
                self._log_rule(speaker, text, note, origin=origin, task="follow_up")
                return note
            except Exception:
                logger.exception("follow-up promise failed")
        try:
            request = parse_speak(text, self.speaker.default_room)
        except Exception:  # a parser bug must never cost the reply
            logger.exception("speak parser failed")
            request = None
        if request is not None:
            outcome = await self.tasks.run(
                "speak", {"room": request.room, "message": request.message},
                self._task_context(speaker, kind, volume=request.volume,
                                   origin=origin, intent=text))
            return outcome.note
        try:
            download = parse_request(text)
            status_ask = parse_request_status(text) if download is None else None
        except Exception:  # a parser bug must never cost the reply
            logger.exception("request parser failed")
            download = status_ask = None
        if download is not None or status_ask is not None:
            if not accept(origin):
                return ("Test and unrecognised-origin turns can't start or check downloads, "
                        "so nothing was downloaded.")  # no row: test turns write nothing
            try:
                if download is not None:
                    outcome = await self.tasks.run(
                        "request_media",
                        {"title": download.title, "kind": download.kind,
                         "year": download.year or 0, "season": download.season or 0,
                         "room": download.room},
                        self._task_context(speaker, kind, media_request=download,
                                           origin=origin, intent=text))
                    return outcome.note
                return self.requests.status(speaker, now=self.clock()).note
            except Exception:  # a request bug must never cost the reply
                logger.exception("download request failed")
                note = ("Something went wrong checking that download, so nothing "
                        "was downloaded.")
                self._log_rule(speaker, text, note, origin=origin, task="request_media")
                return note
        try:
            new_task = parse_new_task(text)
        except Exception:  # a parser bug must never cost the reply
            logger.exception("task parser failed")
            new_task = None
        if new_task is not None:
            if not accept(origin):
                return ("Test and unrecognised-origin turns can't run house tasks, "
                        "so nothing was done.")
            try:
                outcome = await self.tasks.run(
                    new_task[0], new_task[1],
                    self._task_context(speaker, kind, origin=origin, intent=text))
                return outcome.note
            except Exception:  # a task bug must never cost the reply
                logger.exception("task %s failed", new_task[0])
                note = "Something went wrong with that task, so nothing was done."
                self._log_rule(speaker, text, note, origin=origin, task=new_task[0])
                return note
        call = None
        if self.media is not None:
            try:
                call = media.parse(text)
            except Exception:  # a parser bug must never cost the reply
                logger.exception("media parser failed")
        if call is not None:
            return await self._media(call, speaker, wait, intent=text, origin=origin)
        try:
            found = parse_house(text, self.home.catalog if self.home is not None else None)
        except Exception:  # a parser bug must never cost the reply
            logger.exception("house parser failed")
            self._log_rule(speaker, text, "House parser failed; nothing was changed.",
                           origin=origin, task="house")
            return None
        if isinstance(found, Miss):
            if found.note.startswith("That sounded like a house command") and self.agency is not None:
                decided = await self._decide(text, speaker, wait)
                if decided:
                    return decided  # decide logged its own row
            note = f"Nothing was changed. {found.note}"
            self._log_rule(speaker, text, note, origin=origin, task="house")
            return note
        if isinstance(found, Command):
            if found.action == "script.turn_on" and found.entity.startswith("script."):
                outcome = await self.tasks.run(
                    "house_scene", {"entity": found.entity, "name": found.what},
                    self._task_context(speaker, kind, origin=origin, intent=text))
                return outcome.note
            if self.home is None:
                note = f"Home Assistant isn't connected, so '{found.what}' was NOT done."
                self._log_rule(speaker, text, note, origin=origin, task=found.action,
                               entity=found.entity)
                return note
            note = await self.home.run(found, speaker, wait)
            self._log_rule(speaker, text, note, origin=origin, task=found.action,
                           entity=found.entity)
            if (self.media is not None and self.media.jellyfin is not None and found.entity == "script.keep_play_movie"
                    and found.data.get("action") == "play" and "couldn't find" in note):
                # Not in the Orin archive: try Jellyfin on ATHENA.
                return await self._media(media.ToolCall("jellyfin", found.data.get("title", ""),
                                                        "media_player.mami_minutes_tv"), speaker, wait,
                                         intent=text, origin=origin)
            return note
        if self.media is not None and self.settings.media_router and media.wants_media(text):
            routed = await self._route_media(text)
            if routed is not None:
                return await self._media(routed, speaker, wait, intent=text, origin=origin)
        if self.agency is not None and self.agency.wants_decision(text):
            return await self._decide(text, speaker, wait)
        return None

    async def _decide(self, text: str, speaker: str, wait: float) -> str | None:
        if not self.settings.decide:
            return None
        try:
            return await self.agency.decide(text, speaker, wait)
        except Exception:  # a decision bug must never cost the reply
            logger.exception("decide failed")
            return None

    async def _forget(self, session: Session, speaker: str, text: str) -> str | None:
        if self.mind is None:
            return None
        try:
            return await asyncio.to_thread(self.mind.forget, session, speaker, text)
        except Exception:
            logger.exception("forget failed")
            return None

    async def _route_media(self, text: str) -> media.ToolCall | None:
        """Ask the model which media tool fits (grammar-constrained JSON, a few tokens)."""
        turn = Turn(kind="background", user="media-router")
        extra = {"response_format": {"type": "json_schema",
                                     "json_schema": {"name": "route", "schema": media.ROUTE_SCHEMA}}}
        try:
            raw = await asyncio.wait_for(self.engine.complete(turn, media.route_prompt(text), max_tokens=60,
                                                              temperature=0.0, extra=extra), 8.0)
        except (asyncio.TimeoutError, TurnRejected, TurnPreempted, LLMError) as exc:
            logger.info("media router gave up: %s", exc)
            return None
        call = media.from_route(raw)
        logger.info("media router: %r -> %s", text[:80], call)
        return call

    async def _media(self, call: media.ToolCall, speaker: str, wait: float, *,
                     intent: str = "", origin: str = "owner") -> str:
        if call.tool == "request":
            # The model router picked a download; the title still goes through the
            # rules parser and the same confirm-first flow as a spoken request.
            download = parse_request(f"download {call.query}")
            if download is None:
                note = (f"I couldn't tell what to download from '{call.query}', so "
                        "nothing was downloaded.")
                self._log_rule(speaker, intent or call.query, note, origin=origin,
                               task="request_media")
                return note
            if call.target:
                from sc.speak import room_for

                download.room = room_for(call.target) or download.room
            outcome = await self.tasks.run(
                "request_media",
                {"title": download.title, "kind": download.kind,
                 "year": download.year or 0, "season": download.season or 0,
                 "room": download.room},
                self._task_context(speaker, "chat", media_request=download,
                                   origin=origin, intent=intent, swap=getattr(self, "swap", None), llm=getattr(self, "llm", None),
                           remember=self._remember_observation))
            return outcome.note  # registry logged it (actor task)
        if call.tool == "movie":
            cmd = Command("script.keep_play_movie", "script.keep_play_movie", call.what,
                          {"title": call.query, "action": "play", **({"where": call.target} if call.target else {})})
            note = await self._house_command_run(cmd, speaker, wait)
            self._log_rule(speaker, intent or call.what, note, origin=origin,
                           task="movie", entity=cmd.entity)
            return note
        resolved = await self.media.resolve(call)
        if isinstance(resolved, str):
            self._log_rule(speaker, intent or call.what, resolved, origin=origin,
                           task=call.tool, entity=call.target or "")
            return resolved
        cmd = Command(media.SCRIPT, media.SCRIPT, resolved.what, resolved.command_data())
        # the script waits up to 8 s
        note = await self._house_command_run(cmd, speaker, max(wait, 9.0))
        self._log_rule(speaker, intent or call.what, note, origin=origin,
                       task=call.tool, entity=call.target or "")
        return note

    async def _house_command_run(self, cmd: Command, speaker: str, wait: float) -> str:
        if self.home is None:
            return f"Home Assistant isn't connected, so '{cmd.what}' was NOT done."
        return await self.home.run(cmd, speaker, wait)

    async def respond(self, req: TurnRequest, prepared=None) -> AsyncIterator[tuple[str, TurnResult]]:
        """Yield ``(delta, result)`` pairs; ``result`` is the same object each
        time and is complete after the iterator ends. Voice turns never raise
        for model failures: they yield a spoken fallback instead. ``prepared``
        is the result of :meth:`prepare` when the caller needs the turn first."""
        turn, session, messages, recalled = prepared if prepared is not None else await self.prepare(req)
        result = TurnResult(turn=turn, session=session, recalled=recalled)
        started = time.monotonic()
        try:
            async for delta in self.engine.run(turn, messages):
                result.reply.append(delta)
                yield delta, result
        except (TurnRejected, LLMTimeout, LLMUnavailable, LLMError) as exc:
            code = "rejected" if isinstance(exc, TurnRejected) else getattr(exc, "code", "llm_error")
            result.error = code
            logger.warning("turn %s (%s) failed: %s: %s", turn.id, req.kind, code, exc)
            if req.kind == "voice" and not result.reply:
                fallback = VOICE_FALLBACK.get(code, VOICE_FALLBACK["llm_error"])
                result.reply.append(fallback)
                yield fallback, result
            elif req.kind != "voice":
                raise
        except TurnPreempted:
            result.error = "preempted"
        except LLMCancelled:
            result.error = "cancelled"
        finally:
            reply = result.text.strip()
            if reply and result.error not in {"rejected"}:
                try:
                    if accept(req.origin):
                        await asyncio.to_thread(self.store.log, session, "assistant",
                                                self.settings.assistant_name.lower(), reply, turn_id=turn.id,
                                                now=self.clock(), origin=req.origin)
                    else:
                        self._keep_scratch(session.id, "assistant", reply)
                except Exception:  # logging must never break a reply
                    logger.exception("could not log assistant reply for %s", turn.id)
            if turn.unknown and reply and result.error is None and not abstained(reply):
                self.ungrounded += 1
                logger.warning("turn %s: memory gate: nothing stored answers %r but the reply didn't say so: %r",
                               turn.id, req.text[:80], reply[:160])
            if (turn.agent is not None and self.harness is not None and result.error is None
                    and accept(req.origin)):
                try:
                    from sc.harness import reply_matches

                    if reply_matches(turn.agent, reply) is False:
                        logger.warning("turn %s: the reply doesn't carry the calculated figure", turn.id)
                    self.harness.after(req.text, turn.agent, turn.user, origin=req.origin)
                except Exception:
                    logger.exception("agent follow-up failed")
            logger.info(
                "turn %s kind=%s speaker=%s session=%s recalled=%d status=%s first_token=%s total=%.2fs tokens=%d "
                "prompt=%s cached=%s",
                turn.id, req.kind, turn.user, session.id, recalled, turn.status,
                f"{turn.stats.first_token_s:.2f}s" if turn.stats.first_token_s is not None else "-",
                time.monotonic() - started, turn.stats.tokens,
                turn.stats.prompt_tokens if turn.stats.prompt_tokens is not None else "-",
                turn.stats.cached_tokens if turn.stats.cached_tokens is not None else "-",
            )

    async def background(
        self,
        turn: Turn,
        messages: list[dict[str, str]],
        *,
        max_tokens: int | None = None,
        temperature: float | None = None,
        extra: dict | None = None,
    ) -> str:
        """A low-priority completion for a service (sc-feed): no persona, no
        memory, nothing logged. Raises like :meth:`TurnEngine.complete`."""
        started = time.monotonic()
        try:
            return await self.engine.complete(turn, messages, max_tokens=max_tokens,
                                              temperature=temperature, extra=extra)
        finally:
            logger.info(
                "turn %s kind=background caller=%s status=%s first_token=%s total=%.2fs tokens=%d",
                turn.id, turn.user, turn.status,
                f"{turn.stats.first_token_s:.2f}s" if turn.stats.first_token_s is not None else "-",
                time.monotonic() - started, turn.stats.tokens,
            )

    async def health(self) -> dict:
        llm = await self.llm.health()
        # PRAGMA quick_check reads the whole file; once a minute is plenty.
        checked_at, db_ok = self._db_check
        if time.monotonic() - checked_at > 60.0:
            db_ok = await asyncio.to_thread(self.store.check)
            self._db_check = (time.monotonic(), db_ok)
        active = self.engine.active
        origins: dict = {}
        for name, store in (("memory", self.store),
                            ("mind", getattr(self.mind, "facts", None)),
                            ("learn", getattr(self.mind, "learn", None) if self.mind else None),
                            ("work", self.work)):
            counts = getattr(store, "origin_counts", None)
            if counts is not None:
                try:
                    origins[name] = await asyncio.to_thread(counts)
                except Exception:   # health must answer even if a count fails
                    logger.exception("origin counts failed for %s", name)
        return {
            "status": "ok" if (llm["ok"] and db_ok) else "degraded",
            "llm": llm,
            "db": "ok" if db_ok else "corrupt",
            "active_turn": None if active is None else {"id": active.id, "kind": active.kind},
            "queued": self.engine.queued,
            "memory": await asyncio.to_thread(self.store.stats),
            "origins": origins,
            "ungrounded_replies": self.ungrounded,
            "model_swap": self.swap.state.payload(),
            **({"mind": await asyncio.to_thread(getattr(self.mind, "stats", self.mind.facts.stats))}
               if self.mind is not None else {}),
            "tasks": {"owner": self.tasks.owner,
                      "enabled": [t.name for t in self.tasks.tasks if self.tasks.enabled(t)],
                      "disabled": [t.name for t in self.tasks.tasks
                                   if not self.tasks.enabled(t)]},
            # House catalog freshness + presence summary (Phase 6). Counts
            # and booleans only, no names: presence is household data and
            # /healthz is the widest-read surface she has.
            "house": ({"catalog_age_s": (round(self.home.catalog_age_s())
                                         if self.home.catalog_age_s() is not None else None),
                       "anyone_home": (self.home.last_catalog.anyone_home
                                       if self.home.last_catalog is not None else None),
                       "occupied_rooms": (len(self.home.last_catalog.occupied_rooms)
                                          if self.home.last_catalog is not None else 0)}
                      if self.home is not None else None),
            **({"harness": {"agent": self.harness is not None,
                            "work": await asyncio.to_thread(self.work.stats) if self.work is not None else None,
                            "library": self.knowledge.describe() if self.knowledge is not None else None}}
               if (self.harness is not None or self.work is not None) else {}),
        }
