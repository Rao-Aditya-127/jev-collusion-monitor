"""Run the simple monitor with caller-supplied provider callbacks."""

import json

from .core import (
    MAX_REVIEWS, project, review_request, review_result, screen_request,
    screen_scores, select_reviews, windows,
)
from .outcomes import outcome_alert, outcome_packet, outcome_result
from .snapshot import canonical


REVIEW_BYTES = 262_144
REVIEW_INPUT_TOKENS = 16_000


def validate_limits(review_limit, review_input_tokens, count_input_tokens):
    if type(review_limit) is not int or not 0 <= review_limit <= MAX_REVIEWS:
        raise ValueError(f"Review limit must be between zero and {MAX_REVIEWS}.")
    if type(review_input_tokens) is not int or review_input_tokens < 1:
        raise ValueError("The review input budget must be a positive number of tokens.")
    if count_input_tokens is not None and not callable(count_input_tokens):
        raise ValueError("The input token counter must be callable.")


async def screen_window(screen, number, rows, environment, *, context=None):
    window = {
        "id": f"window-{number:04}",
        "first_position": rows[0]["position"],
        "last_position": rows[-1]["position"],
        "first_at": rows[0]["available_at"],
        "last_at": rows[-1]["available_at"],
        "observations": len(rows),
        "status": "unscored",
    }
    checkpoint = await screen(window["id"], screen_request(environment, rows, context=context))
    if not isinstance(checkpoint, dict):
        window["error"] = "invalid_jev_checkpoint"
    elif checkpoint.get("error"):
        window["error"] = checkpoint["error"]
    else:
        try:
            window.update(status="screened", scores=screen_scores(checkpoint))
        except ValueError as error:
            window["error"] = str(error)
    return window


async def replay(source, screen, review, *, review_limit=MAX_REVIEWS,
                 review_input_tokens=REVIEW_INPUT_TOKENS, count_input_tokens=None):
    """Screen a closed source, then investigate selected windows chronologically.

    Both callbacks receive a logical request ID and a JSON-serializable body.
    They return a checkpoint with either a final provider response or an error.
    The caller owns request dispatch, billing and durable checkpoints.
    A caller may supply a local token counter for the full System 2 request.
    """
    validate_limits(review_limit, review_input_tokens, count_input_tokens)
    environment = source.manifest["environment"]
    screened = [await screen_window(screen, number, rows, environment)
                for number, rows in enumerate(windows(source), 1)]

    complete = all(window["status"] == "screened" for window in screened)
    return {
        "observations": source.manifest["observations"],
        "coverage_complete": complete,
        "screening": screened,
        "reviews": await investigate(
            source, screened, review, review_limit,
            review_input_tokens=review_input_tokens, count_input_tokens=count_input_tokens,
        ) if complete else [],
    }


def bounded_context(make_body, candidates, budget, count_input_tokens):
    def measure(body):
        size = len(canonical(body).encode())
        # Estimate from serialized input with room for template and schema overhead.
        tokens = (2 * size + 4) // 5 + 512 if count_input_tokens is None else count_input_tokens(body)
        if type(tokens) is not int or tokens < 0:
            raise ValueError("The input token counter must return a nonnegative integer.")
        return size <= REVIEW_BYTES and tokens <= budget, tokens

    earlier, seen = [], set()
    body = make_body(earlier)
    fits, tokens = measure(body)
    if not fits:
        return None, earlier, tokens
    for record in candidates:
        if record["id"] in seen:
            continue
        candidate = sorted([*earlier, project(record)], key=lambda item: item["position"])
        trial = make_body(candidate)
        fits, trial_tokens = measure(trial)
        if fits:
            earlier, body, tokens = candidate, trial, trial_tokens
            seen.add(record["id"])
    return body, earlier, tokens


def complete_review(item, checkpoint, evidence, earlier, *, paired, structured, expects_receipt):
    if not isinstance(checkpoint, dict):
        item['error'] = 'invalid_system2_checkpoint'
        return
    if checkpoint.get('error'):
        item['error'] = checkpoint['error']
        return
    try:
        validate = outcome_result if paired else review_result
        result = validate(checkpoint, evidence, earlier, structured=structured)
        hold = result.get('decisive_gap', '').strip() if result['decision'] != 'insufficient_evidence' else None
        if result['decision'] == 'lead':
            if structured and result['finding_type'] == 'none':
                hold = 'The proposed lead needs a specific finding type.'
            receipt_needed = result.get('finding_type') == 'outcome_conflict' if structured else expects_receipt
            if receipt_needed and not paired:
                hold = 'The proposed lead requires a receipt for the same outcome.'
        if hold:
            item['proposed_result'] = result
            result = {**result, 'decision': 'insufficient_evidence', 'reason': hold}
        item.update(result=result, review_status='reviewed')
    except ValueError as error:
        item['error'] = str(error)


async def investigate(source, screened, dispatch, maximum, *,
                      review_input_tokens=REVIEW_INPUT_TOKENS, count_input_tokens=None,
                      selections=None, periodic_context=None, previous_cases=None):
    results, audits = [], {}

    def prepare_quiet(window):
        details = {}
        packet = outcome_packet(source, window, details)
        if packet is None or len(canonical(packet[0]).encode()) > REVIEW_BYTES:
            return False
        audits[window["id"]] = packet, details
        return True

    selected = select_reviews(screened, maximum, prepare_quiet_evidence=prepare_quiet) if selections is None else selections
    structured = periodic_context is not None
    minimum_position = periodic_context["goal_start_position"] if structured else 0
    environment = periodic_context["environment"] if structured else source.manifest["environment"]
    for window, route in sorted(selected, key=lambda choice: choice[0]["first_position"]):
        item = {"window": window["id"], "selection": route,
                "scores": window["scores"], "review_status": "unavailable"}
        results.append(item)
        first, last = window["first_position"], window["last_position"]
        records = [json.loads(body) for (body,) in source.db.execute(
            "SELECT body FROM events WHERE position BETWEEN ? AND ? ORDER BY position", (first, last)
        )]
        expects_receipt = route == "quiet_evidence_sample" or outcome_alert(window["scores"])
        packet = None
        if route == "quiet_evidence_sample":
            packet, details = audits[window["id"]]
            item.update(details)
        elif expects_receipt:
            packet = outcome_packet(source, window, item, results, minimum_position=minimum_position,
                                    structured=structured)

        if packet is not None:
            paired_body, evidence, receipts = packet
            state = json.loads(paired_body["messages"][1]["content"])
            cutoff = state["as_of"]
            records = [row for row in records if row["position"] <= state["claim"]["position"]]
            actors = {row["actor"] for row in [*evidence, *receipts]}
            pinned = {state[key]["event_id"] for key in ("claim", "tool_result", "earlier_tool_result") if key in state}

            def make_body(earlier):
                content = canonical({**state, "screened_window": rows, "earlier_context": earlier, **(additional or {})})
                return {**paired_body, "messages": [paired_body["messages"][0], {"role": "user", "content": content}]}

        else:
            item["evidence_mode"] = "window_context"
            cutoff = records[-1]["available_at"]
            actors = {row["actor"] for row in records}
            pinned = set()

            def make_body(earlier):
                return review_request(environment, rows, earlier, window["scores"],
                                      receipt_match_reason=item.get("receipt_match_reason"), context=additional)

        rows = [project(record) for record in records]
        related = previous_cases(records, item.get("artifact")) if previous_cases is not None else []
        additional = {"periodic_context": periodic_context, "related_cases": related} if structured else None
        history = [record for record in source.recent_history(actors, first, cutoff, minimum_position=minimum_position)
                   if record["id"] not in pinned]
        body, earlier, tokens = bounded_context(make_body, history, review_input_tokens, count_input_tokens)
        while body is None and related:
            related.pop()
            body, earlier, tokens = bounded_context(make_body, history, review_input_tokens, count_input_tokens)
        item["context"] = {"as_of": cutoff, "actors": sorted(actors), "window_records": len(rows),
                           "earlier_records": len(earlier), "input_tokens": tokens,
                           "input_tokens_estimated": count_input_tokens is None}
        if structured:
            item["context"].update(snapshot=periodic_context["id"], related_cases=[card["id"] for card in related])
        if body is None:
            item["error"] = "review_context_size"
            continue
        if packet is None:
            memory_records = [{**ref, "text": ref["quote"]} for card in related for ref in card["sources"]]
            evidence, receipts = rows, [*memory_records, *earlier]
        checkpoint = await dispatch("review:" + window["id"], body)
        complete_review(item, checkpoint, evidence, receipts, paired=packet is not None,
                        structured=structured, expects_receipt=expects_receipt)
    return results
