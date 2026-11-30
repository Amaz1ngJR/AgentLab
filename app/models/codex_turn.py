"""In-memory routing state for a single model-driven turn."""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps


_turn = ContextVar("codex_routing_turn", default=None)
TURN_STATE_HEADER = "x-codex-turn-state"


@contextmanager
def codex_turn_scope():
    if current_codex_turn() is not None:
        yield
        return
    token = _turn.set((object(), {}))
    try:
        yield
    finally:
        _turn.reset(token)


def codex_turn(function):
    @wraps(function)
    def run(*args, **kwargs):
        with codex_turn_scope():
            return function(*args, **kwargs)

    return run


def current_codex_turn():
    return _turn.get()
