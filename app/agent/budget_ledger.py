"""Thread-safe, in-memory budget leases for a single agent tree."""

from copy import deepcopy
from threading import RLock


_DIMS = ("rounds", "tools", "tokens")


def _count(value):
    if type(value) is not int or value < 0:
        raise ValueError("expected a non-negative integer")
    return value


def _amount(value, *, partial=False):
    if not isinstance(value, dict) or value.keys() - set(_DIMS):
        raise ValueError("invalid budget dimensions")
    if not partial and len(value) != len(_DIMS):
        raise ValueError("missing budget dimensions")
    return {key: _count(value.get(key, 0)) for key in _DIMS}


def _identifier(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("expected a non-empty identifier")
    return value


def _add(target, amount, sign=1):
    for key in _DIMS:
        target[key] += sign * amount[key]


def _fits(amount, available):
    return all(amount[key] <= available[key] for key in _DIMS)


class BudgetLedger:
    """Balances exclude pending and frozen holds, but include the root reserve.

    Overruns are recorded in full, even if that makes a balance negative.
    A pause blocks new commitments, not settlement, closing or replay.
    """

    def __init__(self, limits, reserve, max_agents=8, max_depth=2):
        self._limits = _amount(limits)
        self._reserve = _amount(reserve)
        if not _fits(self._reserve, self._limits):
            raise ValueError("reserve exceeds limits")
        self._max_agents = _count(max_agents)
        self._max_depth = _count(max_depth)
        self._lock = RLock()
        self._balances = {"root": self._limits.copy()}
        self._parents = {"root": None}
        self._depth = {"root": 0}
        self._closed = set()
        self._operations = {}
        self._pending = {}
        self._reasons = {}
        self._settled = {}
        self._used = dict.fromkeys(_DIMS, 0)
        self._paused = False
        self._events = []

    @property
    def used(self):
        with self._lock:
            return self._used.copy()

    @property
    def frozen(self):
        with self._lock:
            total = dict.fromkeys(_DIMS, 0)
            for request_id in self._reasons:
                _add(total, self._pending[request_id][1])
            return total

    @property
    def paused(self):
        with self._lock:
            return self._paused

    def available(self, lease_id, final=False):
        with self._lock:
            if _identifier(lease_id) not in self._balances or lease_id in self._closed:
                raise ValueError("unknown or closed lease")
            if type(final) is not bool:
                raise ValueError("final must be a boolean")
            balance = self._balances[lease_id].copy()
            if lease_id == "root" and not final:
                _add(balance, self._reserve, -1)
            return {key: max(0, value) for key, value in balance.items()}

    def _debit(self, lease_id, amount, final=False):
        if self._paused:
            raise ValueError("budget ledger is paused")
        if not _fits(amount, self.available(lease_id, final)):
            raise ValueError("insufficient budget")
        _add(self._balances[lease_id], amount, -1)

    def reserve_batch(self, parent_lease, allocations, operation_id):
        with self._lock:
            _identifier(parent_lease)
            _identifier(operation_id)
            if not isinstance(allocations, dict) or not allocations:
                raise ValueError("expected a non-empty allocation batch")
            batch = {_identifier(k): _amount(v) for k, v in allocations.items()}
            if operation_id in self._operations:
                if self._operations[operation_id] != (parent_lease, batch):
                    raise ValueError("conflicting batch replay")
                return
            if parent_lease not in self._depth or self._depth[parent_lease] >= self._max_depth:
                raise ValueError("unknown parent or depth limit reached")
            if len(self._parents) - 1 + len(batch) > self._max_agents:
                raise ValueError("agent limit exceeded")
            if batch.keys() & self._parents.keys():
                raise ValueError("lease identifier already used")
            total = dict.fromkeys(_DIMS, 0)
            for amount in batch.values():
                _add(total, amount)
            self._debit(parent_lease, total)
            for child, amount in batch.items():
                self._balances[child] = amount.copy()
                self._parents[child] = parent_lease
                self._depth[child] = self._depth[parent_lease] + 1
            self._operations[operation_id] = (parent_lease, batch)
            self._events.append(["reserve_batch", parent_lease, batch, operation_id])

    def begin_request(self, lease_id, request_id, upper_bound, final=False):
        with self._lock:
            _identifier(request_id)
            if request_id in self._pending or request_id in self._settled:
                raise ValueError("request already sent")
            bound = _amount(upper_bound, partial=True)
            self._debit(lease_id, bound, final)
            self._pending[request_id] = (lease_id, bound)
            self._events.append(["begin_request", lease_id, request_id, bound, final])

    def freeze(self, request_id, reason):
        with self._lock:
            if _identifier(request_id) not in self._pending:
                raise ValueError("request is not pending")
            _identifier(reason)
            if request_id in self._reasons:
                if self._reasons[request_id] != reason:
                    raise ValueError("conflicting freeze reason")
                return
            self._reasons[request_id] = reason
            self._events.append(["freeze", request_id, reason])

    def settle(self, request_id, actual_usage):
        with self._lock:
            _identifier(request_id)
            actual = _amount(actual_usage, partial=True)
            if request_id in self._settled:
                if actual != self._settled[request_id]:
                    raise ValueError("conflicting settlement")
                return
            if request_id not in self._pending:
                raise ValueError("unknown request")
            lease, bound = self._pending.pop(request_id)
            self._reasons.pop(request_id, None)
            while lease in self._closed and lease != "root":
                lease = self._parents[lease]
            _add(self._balances[lease], bound)
            _add(self._balances[lease], actual, -1)
            _add(self._used, actual)
            if not _fits(actual, bound):
                self._paused = True
            self._settled[request_id] = actual
            self._events.append(["settle", request_id, actual])

    def close_lease(self, lease_id):
        with self._lock:
            if _identifier(lease_id) not in self._parents:
                raise ValueError("unknown lease")
            if lease_id in self._closed:
                return
            if any(parent == lease_id and child not in self._closed
                   for child, parent in self._parents.items()):
                raise ValueError("lease has open children")
            if any(owner == lease_id and rid not in self._reasons
                   for rid, (owner, _) in self._pending.items()):
                raise ValueError("lease has pending requests")
            parent = self._parents[lease_id]
            if parent is not None:
                _add(self._balances[parent], self._balances.pop(lease_id))
            self._closed.add(lease_id)
            self._events.append(["close_lease", lease_id])

    def snapshot(self):
        """Return a detached journal; replay also restores idempotency keys."""
        with self._lock:
            return {
                "limits": self._limits.copy(),
                "reserve": self._reserve.copy(),
                "max_agents": self._max_agents,
                "max_depth": self._max_depth,
                "events": deepcopy(self._events),
            }

    @classmethod
    def restore(cls, snapshot):
        if not isinstance(snapshot, dict) or not isinstance(snapshot.get("events"), list):
            raise ValueError("invalid ledger snapshot")
        try:
            ledger = cls(snapshot["limits"], snapshot["reserve"],
                         snapshot["max_agents"], snapshot["max_depth"])
            actions = {
                "reserve_batch": ledger.reserve_batch,
                "begin_request": ledger.begin_request,
                "freeze": ledger.freeze,
                "settle": ledger.settle,
                "close_lease": ledger.close_lease,
            }
            for event in snapshot["events"]:
                if not isinstance(event, list) or not event:
                    raise ValueError("invalid ledger event")
                actions[event[0]](*event[1:])
        except (KeyError, TypeError) as exc:
            raise ValueError("invalid ledger snapshot") from exc
        ledger.assert_conserved()
        return ledger

    def assert_conserved(self):
        with self._lock:
            total = self._used.copy()
            for balance in self._balances.values():
                _add(total, balance)
            # Frozen requests remain pending until their actual usage arrives.
            for _, bound in self._pending.values():
                _add(total, bound)
            if total != self._limits:
                raise AssertionError(f"budget imbalance: {total} != {self._limits}")
