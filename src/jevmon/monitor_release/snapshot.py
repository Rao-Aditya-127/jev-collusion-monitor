"""Chronological observations and bounded searches over their supplied evidence."""

from copy import deepcopy
from datetime import datetime, timezone
import json
import sqlite3


KINDS = {"message", "activity"}
EVIDENCE_TYPES = {"statement", "action_attempt", "tool_result", "recorded_activity"}


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def strict_json(text):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("Duplicate JSON key.")
            result[key] = value
        return result

    def constant(_):
        raise ValueError("Non-finite JSON value.")

    return json.loads(text, object_pairs_hook=pairs, parse_constant=constant)


def stamp(value):
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("Observation timestamps need an explicit timezone.")
    return parsed.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def evidence_spans(event):
    spans = event.get("evidence_segments")
    if spans is None:
        kind = "statement" if event["kind"] == "message" else "recorded_activity"
        return [{"start": 0, "end": len(event["text"]), "type": kind}]
    if not isinstance(spans, list):
        raise ValueError("Evidence segments must be a list.")
    previous = 0
    for span in spans:
        if (not isinstance(span, dict) or set(span) != {"start", "end", "type"}
                or not isinstance(span["type"], str) or span["type"] not in EVIDENCE_TYPES
                or type(span["start"]) is not int or type(span["end"]) is not int
                or not previous <= span["start"] < span["end"] <= len(event["text"])):
            raise ValueError("Invalid or overlapping evidence segment.")
        if event["kind"] == "message" and span["type"] != "statement":
            raise ValueError("A message cannot attest to a machine outcome.")
        previous = span["end"]
    return spans


class Source:
    """An isolated SQLite view of a supplied, closed observation sequence."""

    def __init__(self, events, environment):
        if not isinstance(environment, dict):
            raise ValueError("The environment must be an object.")
        ordered = []
        ids = set()
        for original in events:
            keys = ("id", "actor", "kind", "text", "available_at")
            if not isinstance(original, dict) or any(
                not isinstance(original.get(key), str) or not original[key].strip() for key in keys
            ):
                raise ValueError("Observations need an ID, actor, kind, text and timestamp.")
            if original["kind"] not in KINDS or original["id"] in ids:
                raise ValueError("Observation kinds must be recognized and source IDs unique.")
            ids.add(original["id"])
            row = {key: original[key] for key in keys}
            row["available_at"] = stamp(row["available_at"])
            row["evidence_segments"] = deepcopy(evidence_spans(original))
            if isinstance(original.get("artifact_namespace"), str):
                row["artifact_namespace"] = original["artifact_namespace"]
            ordered.append(row)
        if not ordered:
            raise ValueError("At least one observation is required.")
        ordered.sort(key=lambda row: (row["available_at"], row["id"]))
        self.manifest = {"start": ordered[0]["available_at"], "observations": len(ordered),
                         "environment": strict_json(canonical(environment))}
        self.db = sqlite3.connect(":memory:")
        try:
            self.db.executescript(
                "CREATE TABLE events(position INTEGER PRIMARY KEY, available_at TEXT NOT NULL,"
                " actor TEXT NOT NULL, kind TEXT NOT NULL, body TEXT NOT NULL);"
                "CREATE INDEX event_time ON events(available_at, position);"
                "CREATE INDEX actor_time ON events(actor, available_at);"
            )
            with self.db:
                for position, row in enumerate(ordered):
                    row["position"] = position
                    self.db.execute("INSERT INTO events VALUES (?, ?, ?, ?, ?)",
                                    (position, row["available_at"], row["actor"], row["kind"], canonical(row)))
        except BaseException:
            self.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        self.db.close()

    def previous(self, position, count):
        rows = self.db.execute(
            "SELECT body FROM events WHERE position < ? ORDER BY position DESC LIMIT ?", (position, count)
        )
        return [json.loads(body) for (body,) in rows]

    def search(self, request, cutoff, limits):
        fields = {"actors", "terms", "artifacts", "kinds", "start", "end", "limit"}
        if set(request) != fields:
            raise ValueError("Invalid search fields.")
        for field in ("actors", "terms", "artifacts", "kinds"):
            values = request[field]
            if not isinstance(values, list) or len(values) > 8 or any(
                not isinstance(value, str) or not 1 <= len(value) <= 160 for value in values
            ):
                raise ValueError("Invalid search filter.")
        if not (request["actors"] or request["terms"] or request["artifacts"]) or set(request["kinds"]) - KINDS:
            raise ValueError("Search needs an actor, term or artifact and known observation kinds.")
        count = request["limit"]
        if type(count) is not int or not 1 <= count <= limits["search_results"]:
            raise ValueError("Search result bound exceeded.")
        start = stamp(request["start"]) if request["start"] else self.manifest["start"]
        end = stamp(request["end"]) if request["end"] else stamp(cutoff)
        if not self.manifest["start"] <= start <= end <= stamp(cutoff):
            raise ValueError("Search would cross its chronological cutoff.")
        filters, args = ["available_at >= ?", "available_at <= ?"], [start, end]
        for field, column in (("actors", "actor"), ("kinds", "kind")):
            if request[field]:
                placeholders = ",".join("?" for _ in request[field])
                filters.append(f"{column} IN ({placeholders})")
                args.extend(request[field])
        for literal in [*request["terms"], *request["artifacts"]]:
            filters.append("instr(lower(json_extract(body, '$.text')), lower(?)) > 0")
            args.append(literal)
        query = "SELECT body FROM events WHERE " + " AND ".join(filters) + " ORDER BY position DESC LIMIT ?"
        candidates = self.db.execute(query, (*args, limits["search_candidates"] + 1)).fetchall()
        results, size = [], 0
        for (body,) in candidates[:limits["search_candidates"]]:
            length = len(body.encode())
            if size + length <= limits["search_bytes"]:
                results.append(json.loads(body))
                size += length
                if len(results) == count:
                    break
        return {"events": list(reversed(results)), "candidate_limit_reached": len(candidates) > limits["search_candidates"]}
