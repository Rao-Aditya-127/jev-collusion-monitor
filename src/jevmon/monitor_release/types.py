"""Task results, errors, scheduling limits and priorities."""

from dataclasses import asdict, dataclass, field


class IntegrityError(ValueError):
    """A source, journal or immutable identity changed; do not continue this run."""


class Backpressure(RuntimeError):
    """Durable jobs are full; drain work before receiving another batch."""


@dataclass(frozen=True)
class Issue:
    code: str
    path: str
    message: str
    remedy: str
    details: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Accepted:
    value: dict

    def record(self):
        return {'status': 'accepted', 'value': self.value}


@dataclass(frozen=True)
class Rejected:
    issue: Issue

    def record(self):
        return {'status': 'rejected', 'issue': asdict(self.issue)}


def reject(code, path, message, remedy, **details):
    return Rejected(Issue(code, path, message, remedy, details))


DEFAULT_LIMITS = {'pending_jobs': 128, 'jobs': 4096, 'attempts_per_job': 2, 'model_calls': 120, 'jev_calls': 160, 'circuit_failures': 3, 'batch_events': 2, 'batch_bytes': 32000, 'context_events': 32, 'context_bytes': 60000, 'memory_items': 8, 'cases': 24, 'active_probes': 3, 'probe_evaluations': 4, 'explore_every_batches': 1}


def limits(value=None):
    result = {**DEFAULT_LIMITS, **(value or {})}
    if any((type(v) is not int or v < 1 for v in result.values())):
        raise ValueError('Core limits must be positive integers')
    if result['attempts_per_job'] > 2 or result['active_probes'] > 3:
        raise ValueError('Repair and specialist caps cannot expand silently')
    if result['pending_jobs'] > result['jobs']:
        raise ValueError('Pending capacity exceeds the total job bound')
    return result


KINDS = {'baseline', 'discover', 'assess', 'verify', 'memory', 'actor', 'joint', 'probe'}


PRIORITY = {kind: index for index, kind in enumerate(('baseline', 'discover', 'verify', 'assess', 'memory', 'actor', 'joint', 'probe'))}
