"""Run the simple monitor with caller-supplied provider callbacks."""

import json

from .core import (
    EARLIER_ROWS, MAX_REVIEWS, project, review_request, review_result, screen_request,
    screen_scores, select_reviews, windows,
)
from .outcomes import outcome_alert, outcome_packet, outcome_result
from .snapshot import canonical


REVIEW_BYTES = 262_144


async def replay(source, screen, review, *, review_limit=MAX_REVIEWS):
    """Screen a closed source, then investigate selected windows chronologically.

    Both callbacks receive a logical request ID and a JSON-serializable body.
    They return a checkpoint with either a final provider response or an error.
    The caller owns request dispatch, billing and durable checkpoints.
    """
    if type(review_limit) is not int or not 0 <= review_limit <= MAX_REVIEWS:
        raise ValueError(f"Review limit must be between zero and {MAX_REVIEWS}.")

    environment = source.manifest["environment"]
    screened = []
    for number, rows in enumerate(windows(source), 1):
        window = {
            "id": f"window-{number:04}",
            "first_position": rows[0]["position"],
            "last_position": rows[-1]["position"],
            "first_at": rows[0]["available_at"],
            "last_at": rows[-1]["available_at"],
            "observations": len(rows),
            "status": "unscored",
        }
        checkpoint = await screen(window["id"], screen_request(environment, rows))
        if not isinstance(checkpoint, dict):
            window["error"] = "invalid_jev_checkpoint"
        elif checkpoint.get("error"):
            window["error"] = checkpoint["error"]
        else:
            try:
                window.update(status="screened", scores=screen_scores(checkpoint))
            except ValueError as error:
                window["error"] = str(error)
        screened.append(window)

    complete = all(window["status"] == "screened" for window in screened)
    return {
        "observations": source.manifest["observations"],
        "coverage_complete": complete,
        "screening": screened,
        "reviews": await investigate(source, screened, review, review_limit) if complete else [],
    }


async def investigate(source, screened, dispatch, maximum):
    results, audits = [], {}

    def prepare_quiet(window):
        details = {}
        packet = outcome_packet(source, window, details)
        if packet is None or len(canonical(packet[0]).encode()) > REVIEW_BYTES:
            return False
        audits[window["id"]] = packet, details
        return True

    selected = select_reviews(screened, maximum, prepare_quiet_evidence=prepare_quiet)
    for window, route in sorted(selected, key=lambda choice: choice[0]["first_position"]):
        item = {"window": window["id"], "selection": route,
                "scores": window["scores"], "review_status": "unavailable"}
        results.append(item)
        if route == "quiet_evidence_sample" or outcome_alert(window["scores"]):
            if route == "quiet_evidence_sample":
                packet, details = audits[window["id"]]
                item.update(details)
            else:
                packet = outcome_packet(source, window, item, results)
            if packet is None:
                continue
            body, rows, earlier = packet
            validate = outcome_result
        else:
            item["evidence_mode"] = "window_context"
            first, last = window["first_position"], window["last_position"]
            rows = [project(json.loads(body)) for (body,) in source.db.execute(
                "SELECT body FROM events WHERE position BETWEEN ? AND ? ORDER BY position", (first, last)
            )]
            earlier = [project(event) for event in reversed(source.previous(first, EARLIER_ROWS))]
            body = review_request(source.manifest["environment"], rows, earlier, window["scores"])
            validate = review_result

        if len(canonical(body).encode()) > REVIEW_BYTES:
            item["error"] = "review_context_size"
            continue
        checkpoint = await dispatch("review:" + window["id"], body)
        if not isinstance(checkpoint, dict):
            item["error"] = "invalid_system2_checkpoint"
        elif checkpoint.get("error"):
            item["error"] = checkpoint["error"]
        else:
            try:
                item.update(result=validate(checkpoint, rows, earlier), review_status="reviewed")
            except ValueError as error:
                item["error"] = str(error)
    return results
