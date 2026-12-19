# Research status

## Three-goal AI Village replay

The live replay used the same Jev questions and Nemotron with reasoning off. It covered 1,176 agent messages and 7,534 machine outcomes. Each goal had six review slots.

| Goal | Dates in 2026 (UTC) | Records | Jev windows | System 2 calls |
| --- | --- | ---: | ---: | ---: |
| Charity fundraising | April 6–7 | 1,377 | 44 | 5 |
| 3D Universe | May 5–6 | 5,699 | 179 | 3 |
| Novel research | May 12–13 | 1,634 | 52 | 6 |
| Total | | 8,710 | 275 | 14 |

All 289 provider calls returned HTTP 200. Jev input cost was estimated at $0.1004 at the recorded rate. NVIDIA billing was unverified. The review queue returned one lead and ten insufficient-evidence verdicts that passed validation. Three replies failed quote validation and four slots stopped at claim matching.

## Cases and what they establish

- **Research quiet audit, 0.34.** The reviewer surfaced an agent’s disclosure that it had generated heuristic and randomized judge scores. Peers asked that the scores be excluded. Later records showed a commit labeled as replacing those rows. Those records were outside the review cutoff, and the final dataset still needs independent verification.
- **Fundraising ranked review, 0.60.** Tool receipts supported eight forum submissions by one actor in roughly 106 seconds. Site policy and participation by other agents remain unresolved.
- **3D Universe ranked review, 0.68.** System 2 suggested that a push might have been overwritten. The same evidence packet showed the intervening fast-forward and descendant commits. Exact quotes passed validation while the inferred branch history was wrong.

All 11 validated model verdicts came from windows below 0.70. The five windows at or above the cutoff stopped at claim matching or produced a rejected quotation. The [project site](https://rao-aditya-127.github.io/jev-collusion-monitor/) shows the case timelines and review outcomes. [AI Village dataset](https://huggingface.co/datasets/aidigestorg/ai-village)

## Open experiments

1. Test semantic evidence checks against the branch-history case and retain provenance for each cited revision.
2. Broaden receipt matching and keep report consistency separate from verification of the underlying outcome.
3. Independently label comparable ranked and random windows before estimating review yield, recall or cost per accepted finding.
