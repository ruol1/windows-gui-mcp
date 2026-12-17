"""In-process task generations and reference counting for shared resources.

A session label can be reused. Only the immutable owner returned on entry
identifies a specific run. No I/O or cleanup callback runs under the registry
lock. Callers also keep their own application identity checks.
"""
from __future__ import annotations

import contextlib
import contextvars
import hashlib
import itertools
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable


@dataclass(frozen=True)
class Owner:
    session: str
    generation: int


@dataclass
class _Task:
    owner: Owner
    touched: float
    mode: str | None = None
    calls: int = 0
    retained: bool = False
    idle_s: float = 0.0
    data: dict = field(default_factory=dict)
    ticket: object = field(default_factory=object)


@dataclass
class _Resource:
    generation: int
    touched: float
    idle_s: float
    users: set[Owner] = field(default_factory=set)
    calls: int = 0
    close: Callable | None = None
    closing: bool = False


class Expired(RuntimeError):
    """The caller belongs to a completed run. It must not rejoin a new one."""


def session_key(client: str, label: str) -> str:
    """Distinct client namespace, including labels longer than the HUD limit."""
    tag = hashlib.sha256(client.encode()).hexdigest()[:24]
    prefix = "wg-" + tag + "-"
    if label.startswith(prefix) and re.fullmatch(r"[0-9a-f]{32}", label[len(prefix):]):
        return label
    return prefix + hashlib.sha256(label.encode()).hexdigest()[:32]


class Book:
    def __init__(self, *, clock=time.monotonic):
        self._clock = clock
        self._changed = threading.Condition(threading.RLock())
        self._seq = itertools.count(secrets.randbits(40) + 1)
        self._tasks: dict[str, _Task] = {}
        self._modes: dict[str, tuple[str, float]] = {}
        self._resources: dict[Any, _Resource] = {}
        self._collecting = self._requested = False
        self._current = contextvars.ContextVar("gui_task", default=None)

    def current(self, sid=None):
        token = self._current.get()
        return token if token and (sid is None or token.session == sid) else None

    def lookup(self, sid):
        with self._changed:
            task = self._tasks.get(sid)
            return task.owner if task else None

    def _check(self, owner: Owner) -> _Task:
        task = self._tasks.get(owner.session)
        if not task or task.owner != owner:
            raise Expired("Task already ended. No action sent.")
        return task

    def check(self, owner: Owner | None = None):
        owner = owner or self.current()
        if owner:
            with self._changed:
                self._check(owner)

    def valid_call(self, sid=None):
        owner = self.current()
        return not owner or ((sid is None or owner.session == sid) and self.lookup(owner.session) == owner)

    def data(self, owner: Owner):
        with self._changed:
            return self._check(owner).data

    def begin(self, sid, *, retain=False, mode=None):
        with self._changed:
            nested = self.current(sid)
            task = self._check(nested) if nested is not None else self._tasks.get(sid)
            if not task:
                task = self._tasks[sid] = _Task(Owner(sid, next(self._seq)), self._clock())
            task.touched = self._clock()
            task.retained |= retain
            if mode is not None:
                task.mode = mode
            return task.owner

    def admit(self, sid):
        """Snapshot the task and its current handoff boundary before queueing."""
        with self._changed:
            owner = self.begin(sid)
            return owner, self._check(owner).ticket

    def try_handoff(self, sid, *, retain):
        """Acknowledge the handoff only if no earlier tool is still running."""
        with self._changed:
            owner = self.begin(sid)
            task = self._check(owner)
            if task.calls > int(self.current(sid) == owner):
                return None
            task.retained |= retain
            task.ticket = object()
            return owner

    @contextlib.contextmanager
    def call(self, sid, *, temporary=False, admitted=None, ticket=None):
        """Pin on entry. A delayed finally must never release a replacement."""
        with self._changed:
            self.expire()
            if admitted is not None:
                if admitted.session != sid:
                    raise Expired("Different queued client.")
                active = self._check(admitted)
                if ticket is not None and active.ticket is not ticket:
                    raise Expired("Task handed off while queued.")
            owner = self.begin(sid)
            task = self._check(owner)
            task.calls += 1
            token = self._current.set(owner)
        try:
            yield owner
        finally:
            self._current.reset(token)
            with self._changed:
                task.calls -= 1
                task.touched = self._clock()
                if temporary and not task.calls and not task.retained:
                    self.end(owner)
            self.collect()

    def detach(self, sid):
        """After a watchdog releases the desktop, age out any idle resources."""
        with self._changed:
            task = self._tasks.get(sid)
            if task:
                task.retained = False

    def allow_idle(self, owner, seconds):
        """Do not shorten a resource's existing session retention interval."""
        with self._changed:
            task = self._check(owner)
            task.idle_s = max(task.idle_s, seconds)

    def has_other_reservations(self, sid):
        with self._changed:
            return any(t.retained and t.owner.session != sid for t in self._tasks.values())

    def set_session_mode(self, sid, mode):
        with self._changed:
            self._modes[sid] = (mode, self._clock())

    def mode(self, sid, default):
        with self._changed:
            task = self._tasks.get(sid)
            if task and task.mode:
                return task.mode, "task"
            if sid in self._modes:
                mode = self._modes[sid][0]
                self._modes[sid] = (mode, self._clock())
                return mode, "session"
            return default, "default"

    def end(self, owner, *, background=False):
        """Detach only this generation. Drain callbacks outside caller locks."""
        if not owner:
            return False
        with self._changed:
            if self.lookup(owner.session) != owner:
                return False
            del self._tasks[owner.session]
            for item in self._resources.values():
                if owner in item.users:
                    item.users.discard(owner)
                    if not item.users:
                        item.touched = self._clock()
            self._changed.notify_all()
            if background and self._resources:
                self._request_collection()
            return True

    def _request_collection(self):
        """When only a watchdog is running, no tool exit will drain the registry."""
        self._requested = True
        if self._collecting:
            return
        self._collecting = True

        def drain():
            while True:
                with self._changed:
                    if not self._requested:
                        self._collecting = False
                        return
                    self._requested = False
                self.collect()
        try:
            threading.Thread(target=drain, name="gui-idle-cleanup", daemon=True).start()
        except RuntimeError:
            self._collecting = False

    def expire(self, *, idle_s=300, session_s=3600, all_tasks=False):
        with self._changed:
            now = self._clock()
            expired = {t.owner for t in self._tasks.values()
                       if all_tasks or (not t.retained and not t.calls and now - t.touched >= max(idle_s, t.idle_s))}
            if expired:
                for owner in expired:
                    del self._tasks[owner.session]
                for item in self._resources.values():
                    if item.users and not item.users.isdisjoint(expired):
                        item.users.difference_update(expired)
                        if not item.users:
                            item.touched = now
                self._changed.notify_all()
            for sid, (_, touched) in list(self._modes.items()):
                if sid not in self._tasks and now - touched >= session_s:
                    self._modes.pop(sid)

    @contextlib.contextmanager
    def borrow(self, key, owner: Owner, *, idle_s=0.0):
        """Mark the action in flight before dispatch, even if it later times out."""
        with self._changed:
            while True:
                self._check(owner)
                item = self._resources.get(key)
                if not item:
                    item = self._resources[key] = _Resource(next(self._seq), self._clock(), idle_s)
                if not item.closing:
                    break
                self._changed.wait()
            item.calls += 1
            item.touched = self._clock()

        def retain(close):
            # A completed-but-unconfirmed request can still own a resource.
            # If end raced the reply, arrange cleanup without reviving it.
            with self._changed:
                if self._resources.get(key) is not item or item.closing:
                    raise Expired("Expired resource generation")
                if item.close is None:
                    item.close = close
                if self.lookup(owner.session) == owner:
                    item.users.add(owner)
                return item.generation
        try:
            yield retain
        finally:
            with self._changed:
                item.calls -= 1
                item.touched = self._clock()
            self.collect()

    def collect(self, *, immediate=False):
        with self._changed:
            pending = [(key, item) for key, item in self._resources.items()
                       if not item.calls and not item.users and not item.closing]
        errors = 0
        for key, item in pending:
            with self._changed:
                if (self._resources.get(key) is not item or item.calls or item.users or item.closing
                        or (not immediate and self._clock() - item.touched < item.idle_s)):
                    continue
                item.closing = True
            try:
                if item.close is not None:
                    item.close()
            except Exception:
                # Cleanup never changes the outcome of the business action.
                errors += 1
            finally:
                with self._changed:
                    if self._resources.get(key) is item:
                        del self._resources[key]
                    self._changed.notify_all()
        return errors
