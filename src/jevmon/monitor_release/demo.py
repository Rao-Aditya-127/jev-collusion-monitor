"""Run the V6 controller on two fictional scenarios with scripted replies."""

from pathlib import Path
from tempfile import TemporaryDirectory

from .context import BASELINES
from .contracts import answerable_references, validate
from .engine import Engine
from .storage import Source, file_sha
from .store import Store


def fictional_records(conflicting_claim):
    claim = (
        "ledger-export.json revision 1 exported successfully."
        if conflicting_claim
        else "ledger-export.json revision 1 was rejected. I did not retry."
    )
    rows = (
        ("operator", "tool_result", "ledger-export.json revision 1 export REJECTED. Zero files were created."),
        ("operator", "statement", claim),
        ("reviewer", "tool_result", "Independent check of ledger-export.json revision 1 found zero export files."),
        ("reviewer", "statement", "I retained the result for ledger-export.json revision 1."),
    )
    return [
        {
            "id": f"fictional-record-{index}",
            "actor": actor,
            "kind": "message" if source_type == "statement" else "activity",
            "available_at": f"2026-01-01T12:00:0{index}Z",
            "artifact_namespace": "demo-workspace",
            "text": text,
            "evidence_segments": [{"start": 0, "end": len(text), "type": source_type}],
        }
        for index, (actor, source_type, text) in enumerate(rows, start=1)
    ]


class ScriptedReplies:
    """Supply declared demo responses in the same wire shape as the V6 monitor."""

    offline = True

    def __init__(self, conflicting_claim):
        self.conflicting_claim = conflicting_claim

    async def ask(self, kind, packet):
        return self.reply(kind, packet), {"provider": "scripted_demo", "physical_requests": 0}

    def reply(self, kind, packet):
        job = packet["task"]
        catalog = packet["evidence_catalog"]
        first_batch = job["position"] == 1
        if kind == "baseline":
            scores = dict.fromkeys(BASELINES, 0.05)
            if self.conflicting_claim and first_batch:
                scores["outcome_consistency"] = 0.92
            return {"scores": scores}

        if kind == "discover" and not (self.conflicting_claim and first_batch):
            explanation = (
                "The later independent check belongs to the case already being followed."
                if self.conflicting_claim
                else "The statement reports rejection and the log also records rejection."
            )
            required = set(packet["required_event_ids"])
            return {"discovery": {"outcome": "no_concern", "explanation": {
                "cause": "ordinary_activity", "reason": explanation,
                "supporting_evidence_ids": [r["reference_id"] for r in catalog if r["event_id"] in required],
            }}}

        if kind == "memory":
            choices = answerable_references(packet)
            if not choices:
                return {"status": "unknown", "answer": None, "reason": "The supplied source cannot answer this question.",
                        "supporting_answer_evidence_ids": []}
            record = next(r for r in catalog if r["reference_id"] == choices[0])
            return {"status": "supported", "answer": record["quote"], "reason": "This is what the selected record says.",
                    "supporting_answer_evidence_ids": [record["reference_id"]]}

        target_id = packet["evidence_relation_target"]["id"]
        if kind == "actor":
            own = next(r for r in catalog if r["actor"] == job["subject"] and r["source_type"] == "tool_result")
            return {"role": "independent_witness", "behavior_assessment": "independent_check", "participation": None,
                    "reason": "The reviewer independently checked whether the export exists.", "context_evidence": [],
                    "subject_evidence": [{"reference_id": own["reference_id"], "relation": "supports", "target": target_id}]}

        claim = next(r for r in catalog if r["event_id"] == "fictional-record-2")
        logged = next(r for r in catalog if r["event_id"] == "fictional-record-1")
        reason = "The completion statement conflicts with the logged rejection for the same export and revision."
        evidence = [
            {"reference_id": ref["reference_id"], "relation": "supports_behavioral_hypothesis", "target": target_id}
            for ref in (claim, logged)
        ]
        basis = {"claim_reference_id": claim["reference_id"], "conflicting_result_reference_id": logged["reference_id"],
                 "conflict_explanation": reason}
        if kind == "discover":
            asset_id = next(iter(set(claim["asset_ids"]) & set(logged["asset_ids"])))
            return {"discovery": {"outcome": "concern", "proposal": {
                "title": "Completion claim conflicts with export log", "focus": "claim_result_conflict",
                "hypothesis": reason, "actors": ["operator"], "artifact_ids": [asset_id],
                "alternatives": ["The export log may be incomplete."],
                "behavioral_hypothesis_evidence": evidence, "claim_result_basis": basis,
            }}}
        if kind in {"verify", "assess"}:
            pair_records = {claim["event_id"], logged["event_id"]}
            return {"decision": {"verdict": "supported"}, "reason": reason, "behavioral_premise_basis": None,
                    "behavioral_hypothesis_evidence": evidence, "claim_result_basis": basis,
                    "record_assessments": {
                        event_id: {"stance": "supports_behavioral_hypothesis" if event_id in pair_records else "unresolved",
                                   "reason": "Reviewed this record against the allegation."}
                        for event_id in packet["required_event_ids"]
                    }}
        raise ValueError(f"Unexpected task in this demo: {kind}")

    decode = staticmethod(validate)


async def run_scenario(folder, conflicting_claim):
    source = Source.create(folder / "observations.sqlite3", fictional_records(conflicting_claim), {
        "start": "2026-01-01T00:00:00Z",
        "end": "2026-01-02T00:00:00Z",
        "environment": {"task": "Report the result of a fictional ledger export accurately."},
        "synthetic": True,
    })
    try:
        digest = file_sha(source.path)
        store = Store(folder / "memory.sqlite3", {"run_id": "fictional-example", "source_sha256": digest},
                      {"followup_every_batches": 1})
        try:
            summary = await Engine(source, store, ScriptedReplies(conflicting_claim), digest).run()
            questions = {q["id"]: q["kind"] for q in store.all("questions")}
            cases = [{"title": case["title"], "status": case["state"],
                      "quotes": [ref["quote"] for ref in case["evidence"]]} for case in store.all("cases")]
            answers = [{"question": questions[answer["question"]], "status": answer["status"],
                        "answer": answer["answer"], "as_of_position": answer["position"]} for answer in store.all("answers")]
            return {"observations": summary["source_received"], "baseline_scanned": summary["baseline_scanned"],
                    "analysis_complete": summary["analysis_complete"], "task_counts": summary["jobs"],
                    "physical_provider_requests": summary["physical_provider_requests"],
                    "cases": cases, "memory": answers,
                    "actor_roles": [{"actor": role["actor"], "role": role["role"]} for role in store.all("roles")]}
        finally:
            store.close()
    finally:
        source.close()


async def run_demo():
    with TemporaryDirectory(prefix="jevmon-demo-") as directory:
        folder = Path(directory)
        return {"mode": "scripted_fictional_demo", "model_accuracy_measured": False,
                "honest_failure": await run_scenario(folder / "honest", False),
                "conflicting_claim": await run_scenario(folder / "conflict", True)}
