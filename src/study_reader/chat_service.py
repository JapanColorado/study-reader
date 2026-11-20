"""Decides how each message reaches Claude (fork from the book session, resume
the chat's own session, or fall back) and runs it off the GUI thread."""

from __future__ import annotations

import asyncio
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QObject, Signal

from . import claude_client as cc
from .document import Document

PARTIAL_CONTEXT_CHARS = 200_000
MAKING_AT_ONCE = 3  # Make with Claude requests running at the same time


@dataclass
class BookRef:
    id: int
    path: str
    title: str
    base_session_id: str | None
    context_mode: str | None  # None | "full" | "partial"


@dataclass
class Job:
    chat_id: int
    # None: not about a book (a chat about a practice question from none, or a question's next
    # version): a session of its own with no book in it.
    book: BookRef | None
    chat_session_id: str | None
    message: str  # the user's message (or our own request, e.g. a grading prompt)
    snippets: list[cc.Snippet] = field(default_factory=list)
    history: list[tuple[str, str]] = field(default_factory=list)  # (role, text) before this message
    page: int = 0
    model: str | None = None
    # Branch from an earlier reply (regenerate / edit): chat_session_id is that reply's
    # session and this its message uuid; the turn forks from there.
    resume_at: str | None = None
    # Sent with the message but not part of it (e.g. the user's quiz answers).
    context: str = ""
    # A side request (grading a quiz answer): always fork, so the chat's session doesn't continue it.
    detached: bool = False


def _extract_text(path: str) -> str:
    doc = Document(path)
    try:
        return doc.full_text()
    finally:
        doc.close()


def _extract_window(path: str, page: int) -> str:
    doc = Document(path)
    try:
        return doc.text_window(min(page, doc.page_count - 1), PARTIAL_CONTEXT_CHARS)
    finally:
        doc.close()


def _too_long(error: Exception) -> bool:
    msg = str(error).lower()
    return any(s in msg for s in ("too long", "too large", "context window", "context length"))


def _replay(history: list[tuple[str, str]]) -> str:
    lines = [f"{'Me' if role == 'user' else 'You'}: {text}" for role, text in history]
    return "Earlier in this conversation:\n<transcript>\n" + "\n\n".join(lines) + "\n</transcript>"


class ChatService:
    """Events are reported through emit(name, *args):
    status(book_id, text), base(book_id, session_id, mode), delta(chat_id, text),
    done(chat_id, session_id, text, message_uuid), failed(chat_id, message),
    for quiz grading graded(answer_id, text), gradeFailed(answer_id, message),
    titled(chat_id, title) when a chat's auto-title is ready, varied(question_id, text) and
    variantFailed(question_id, message) for a question's next version (variants.py), and for Make with Claude
    (deck_maker.py) made(batch_id, session_id, text) and makeFailed(batch_id, message), and for a page's
    read-aloud narration (narration.py) narrated(book hash, page, key, text) and
    narrationFailed(book hash, page, message)."""

    def __init__(self, emit: Callable[..., None], sessions_dir: str | Path):
        self.emit = emit
        self.sessions_dir = Path(sessions_dir)
        self._locks: dict[int, asyncio.Lock] = {}
        self._base: dict[int, tuple[str | None, str]] = {}
        self._making: asyncio.Semaphore | None = None  # made on the worker's loop
        self._making_tasks: set[asyncio.Task] = set()
        self._narrating: set[asyncio.Task] = set()
        self._narration_litter = False  # a narration was cut short, leaving its session behind

    def forget_base(self, book_id: int) -> None:
        """Drop the cached base session, e.g. after the book's file was replaced."""
        self._base.pop(book_id, None)

    def cwd(self, book_id: int | None) -> Path:
        """Where a book's sessions are (None: bookless ones). The bookless folder keeps its old
        name, "cards", so existing sessions there aren't orphaned."""
        return self.sessions_dir / (f"book-{book_id}" if book_id is not None else "cards")

    async def ensure_base(self, job: Job) -> tuple[str | None, str]:
        """Return (base session id, mode), priming the book session if needed."""
        book = job.book
        cwd = self.cwd(book.id)
        async with self._locks.setdefault(book.id, asyncio.Lock()):
            sid, mode = self._base.get(book.id, (book.base_session_id, book.context_mode))
            if mode == "partial":
                return None, "partial"
            if cc.session_exists(sid, cwd):
                return sid, "full"
            try:
                self.emit("status", book.id, "Reading the book…")
                text = await asyncio.to_thread(_extract_text, book.path)
                sid, mode = None, "partial"
                if cc.fits_in_context(text):
                    self.emit("status", book.id, "Sharing the book with Claude (one-time, may take a minute)…")
                    try:
                        res = await cc.run_turn(cc.priming_blocks(book.title, text), cwd=cwd, model=job.model)
                        sid, mode = res.session_id, "full"
                    except cc.ClaudeError as e:
                        if not _too_long(e):
                            raise
            finally:
                self.emit("status", book.id, "")
            self._base[book.id] = (sid, mode)
            self.emit("base", book.id, sid or "", mode)
            return sid, mode

    async def ask(self, job: Job) -> None:
        streamed = False

        def on_delta(text: str) -> None:
            nonlocal streamed
            streamed = True
            self.emit("delta", job.chat_id, text)

        try:
            try:
                res = await self._turn(job, job.chat_session_id, on_delta)
            except cc.ClaudeError:
                if not job.resume_at or streamed:
                    raise
                # The branch point couldn't be loaded: start over from the book and replay.
                res = await self._turn(job, None, on_delta)
            self.emit("done", job.chat_id, res.session_id, res.text, res.message_uuid or "")
        except Exception as e:
            self.emit("failed", job.chat_id, str(e) or type(e).__name__)

    async def grade(self, job: Job, answer_id: int) -> None:
        """Ask Claude to grade a quiz answer, as a detached turn from the quiz's reply."""
        await self._side_turn(job, answer_id, "graded", "gradeFailed")

    async def vary(self, job: Job, question_id: int) -> None:
        """Ask Claude for a practice question's next version with new numbers, as a detached turn like grading."""
        await self._side_turn(job, question_id, "varied", "variantFailed")

    async def _side_turn(self, job: Job, id: int, done: str, failed: str) -> None:
        """A detached turn whose reply is reported as done(id, text), or failed(id, message)."""
        try:
            try:
                res = await self._turn(job, job.chat_session_id, None)
            except cc.ClaudeError:
                if not job.chat_session_id:
                    raise
                res = await self._turn(job, None, None)
            self.emit(done, id, res.text)
        except Exception as e:
            self.emit(failed, id, str(e) or type(e).__name__)

    async def title(self, chat_id: int, message: str, passage: str, reply: str) -> None:
        """Name a chat from its first exchange. Failures are ignored: the chat keeps its title."""
        try:
            title = await cc.chat_title(message, passage, reply, cwd=self.sessions_dir / "titles")
        except Exception:
            return
        if title:
            self.emit("titled", chat_id, title)

    async def make(self, batch_id: int, blocks: list[dict], fresh_blocks: list[dict] | None, session_id: str | None,
                   model: str) -> None:
        """A Make with Claude request (deck_maker.py) in a bookless session: blocks resume the
        batch's session; with none (its first request), or if it is gone, fresh_blocks start a
        new one. Attached files are read here, off the GUI thread."""
        from . import deck_maker

        if self._making is None:
            self._making = asyncio.Semaphore(MAKING_AT_ONCE)
        task = asyncio.current_task()
        self._making_tasks.add(task)
        cwd = self.sessions_dir / "decks"
        try:
            async with self._making:
                resume = session_id if session_id and cc.session_exists(session_id, cwd) else None
                content = blocks if resume else (fresh_blocks or blocks)
                content = await asyncio.to_thread(deck_maker.expand_files, content)
                res = await cc.run_turn(content, cwd=cwd, model=model, resume=resume,
                                        system_prompt=deck_maker.SYSTEM_PROMPT)
            self.emit("made", batch_id, res.session_id, res.text)
        except Exception as e:
            self.emit("makeFailed", batch_id, str(e) or type(e).__name__)
        finally:
            self._making_tasks.discard(task)

    async def narrate(self, book: str, page: int, key: str, blocks: list[dict]) -> None:
        """A page's read-aloud narration (narration.py), in a fresh bookless session that is
        deleted afterwards (it holds the page's picture)."""
        from . import narration

        task = asyncio.current_task()
        self._narrating.add(task)
        cwd = self.sessions_dir / "narration"
        tidy = False
        try:
            res = await asyncio.wait_for(
                cc.run_turn(blocks, cwd=cwd, model=narration.MODEL, system_prompt=narration.SYSTEM_PROMPT,
                            thinking=False),
                narration.TIMEOUT,
            )
            tidy = True
            await asyncio.to_thread(cc.forget_session, res.session_id, cwd)
            self.emit("narrated", book, page, key, res.text)
        except Exception as e:
            self.emit("narrationFailed", book, page, str(e) or type(e).__name__)
        finally:
            self._narrating.discard(task)
            # A turn timed out or cancelled never said which session it was: once no narration
            # is running, everything left in the folder is one of those.
            self._narration_litter |= not tidy
            if self._narration_litter and not self._narrating:
                self._narration_litter = False
                threading.Thread(target=cc.forget_sessions, args=(cwd,), daemon=True).start()

    def stop_narrating(self) -> None:
        """Cancel the narration requests on their way; they report nothing."""
        for task in self._narrating:
            task.cancel()

    def stop_making(self) -> None:
        """Cancel every Make with Claude request, running or waiting its turn; they report nothing."""
        for task in self._making_tasks:
            task.cancel()

    async def _turn(self, job: Job, chat_session_id: str | None, on_delta) -> cc.TurnResult:
        cwd = self.cwd(job.book.id if job.book else None)
        extra: list[str] = []
        resume_at = None
        if cc.session_exists(chat_session_id, cwd):
            resume, resume_at = chat_session_id, job.resume_at
            fork = bool(resume_at) or job.detached
        elif job.book is None:  # nothing to fork from: a new session, with the chat so far replayed
            resume, fork = None, False
            if job.history:
                extra.append(_replay(job.history))
        else:
            base, mode = await self.ensure_base(job)
            resume, fork = base, bool(base)
            if mode == "partial":
                window = await asyncio.to_thread(_extract_window, job.book.path, job.page)
                extra.append(
                    f"I am reading \"{job.book.title}\". It is too long to share in full; "
                    f"here are the pages around where I am:\n<book_excerpt>\n{window}\n</book_excerpt>"
                )
            if job.history:
                extra.append(_replay(job.history))
        if job.context:
            extra.append(job.context)
        blocks = cc.build_blocks(job.message, job.snippets, "\n\n".join(extra))
        return await cc.run_turn(
            blocks, cwd=cwd, model=job.model, resume=resume, fork=fork, resume_at=resume_at, on_delta=on_delta,
        )


class ChatWorker(QObject):
    """Runs ChatService on a background asyncio loop; results arrive as Qt signals."""

    status = Signal(int, str)
    base = Signal(int, str, str)
    delta = Signal(int, str)
    done = Signal(int, str, str, str)
    failed = Signal(int, str)
    graded = Signal(int, str)
    gradeFailed = Signal(int, str)
    varied = Signal(int, str)
    variantFailed = Signal(int, str)
    titled = Signal(int, str)
    made = Signal(int, str, str)
    makeFailed = Signal(int, str)
    narrated = Signal(str, int, str, str)
    narrationFailed = Signal(str, int, str)

    def __init__(self, sessions_dir: str | Path, parent: QObject | None = None):
        super().__init__(parent)
        self.service = ChatService(self._emit, sessions_dir)
        self._asks: dict = {}  # chat id -> the concurrent future of its reply on the way
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self.loop.run_forever, daemon=True, name="claude-worker")
        self._thread.start()

    def _emit(self, name: str, *args) -> None:
        getattr(self, name).emit(*args)

    def submit(self, job: Job) -> None:
        future = asyncio.run_coroutine_threadsafe(self.service.ask(job), self.loop)
        self._asks[job.chat_id] = future
        future.add_done_callback(lambda f, c=job.chat_id: self._asks.get(c) is f and self._asks.pop(c, None))

    def stop(self, chat_id: int) -> None:
        """Stop the reply on its way to a chat; it reports nothing more (no done or failed)."""
        future = self._asks.pop(chat_id, None)
        if future is not None:
            future.cancel()

    def forget_sessions(self, book_id: int | None, session_ids: list[str], wait: bool = True) -> None:
        """Delete Claude sessions (a throwaway chat's), after any reply still running in them is
        stopped (wait), or right away."""
        cwd = self.service.cwd(book_id)
        if not wait:
            for sid in session_ids:
                cc.forget_session(sid, cwd)
            return

        async def forget() -> None:
            await asyncio.sleep(0.5)  # let a stopped reply's CLI exit before its session goes
            for sid in session_ids:
                await asyncio.to_thread(cc.forget_session, sid, cwd)

        asyncio.run_coroutine_threadsafe(forget(), self.loop)

    def forget_base(self, book_id: int) -> None:
        self.loop.call_soon_threadsafe(self.service.forget_base, book_id)

    def submit_grade(self, job: Job, answer_id: int) -> None:
        asyncio.run_coroutine_threadsafe(self.service.grade(job, answer_id), self.loop)

    def submit_variant(self, job: Job, question_id: int) -> None:
        asyncio.run_coroutine_threadsafe(self.service.vary(job, question_id), self.loop)

    def submit_title(self, chat_id: int, message: str, passage: str, reply: str) -> None:
        asyncio.run_coroutine_threadsafe(self.service.title(chat_id, message, passage, reply), self.loop)

    def submit_make(self, batch_id: int, blocks: list[dict], fresh_blocks: list[dict] | None,
                    session_id: str | None, model: str) -> None:
        asyncio.run_coroutine_threadsafe(self.service.make(batch_id, blocks, fresh_blocks, session_id, model), self.loop)

    def stop_making(self) -> None:
        self.loop.call_soon_threadsafe(self.service.stop_making)

    def submit_narration(self, book: str, page: int, key: str, blocks: list[dict]) -> None:
        asyncio.run_coroutine_threadsafe(self.service.narrate(book, page, key, blocks), self.loop)

    def stop_narrating(self) -> None:
        self.loop.call_soon_threadsafe(self.service.stop_narrating)

    def shutdown(self) -> None:
        self.loop.call_soon_threadsafe(self.loop.stop)
