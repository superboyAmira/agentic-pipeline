"""Deterministic batch protocol for opt-in project boundary checks."""
from contextlib import contextmanager
import hashlib
import json
import tempfile

from .privacy import unique_fields


def cases():
    """Keep duplicate rows ordered. Repeat an identical request after other inputs."""
    def case(name, *rows, fail_output=False):
        return dict(name=name, rows=list(rows), fail_output=fail_output)

    repeated = case("repeat", ["b", "2"], ["a", "1"])
    return [
        repeated,
        case("conflict", ["a", "1"], ["a", "2"]),
        case("duplicate", ["a", "1"], ["a", "1"]),
        case("overlap", ["a", "1"], ["a/b", "2"]),
        case("escaping", ["a|b", '"\\\t\n\r\x00\x1b']),
        case("empty"),
        case("invalid", ["a"]),
        case("large", *[[str(i), "x" * 32] for i in range(1024)]),
        case("output_failure", ["a", "1"], fail_output=True),
        repeated,
    ]


def _encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()


NAMES = tuple(case["name"] for case in cases())
INPUT = _encode(cases())
SUITE = hashlib.sha256(INPUT).hexdigest()


@contextmanager
def stdin():
    # A regular anonymous file avoids pipe backpressure before output capture begins.
    with tempfile.TemporaryFile() as stream:
        stream.write(INPUT)
        stream.seek(0)
        yield stream


def oracle(path):
    try:
        with path.open("rb") as stream:
            data = stream.read(16385)
        expected = json.loads(data.decode(), object_pairs_hook=unique_fields)
        if (len(data) <= 16384 and isinstance(expected, dict) and expected.keys() == set(NAMES)
                and len(_encode([expected[name] for name in NAMES])) <= 16384):
            return hashlib.sha256(data).hexdigest(), expected
    except (OSError, ValueError, RecursionError):
        pass
    raise ValueError("expected a bounded boundary oracle with one result per case name")


def compare(output, expected):
    """Compare strict JSON values without persisting the project output or oracle."""
    try:
        actual = json.loads(output.decode(), object_pairs_hook=unique_fields)
        if isinstance(actual, list) and len(actual) == len(NAMES):
            mismatches = [name for name, value in zip(NAMES, actual)
                          if _encode(value) != _encode(expected[name])]
            return dict(suite=SUITE, mismatches=list(dict.fromkeys(mismatches)))
    except (ValueError, RecursionError):
        pass
    raise ValueError("invalid boundary response")
