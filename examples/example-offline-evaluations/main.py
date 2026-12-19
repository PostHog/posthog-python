"""Run a synthetic offline evaluation, with explicit scorer setup and durable replay.

Set POSTHOG_SECRET_KEY to a project secret API key or a personal API key.
Uploads need offline_evaluation_ingestion:write. Looking up a scorer needs
llm_analytics:read and --create-scorer needs llm_analytics:write.
"""

import argparse
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from posthog.ai.evaluations import (
    BooleanScorerConfig,
    BulkUploadError,
    EvaluationAPIError,
    EvaluationItem,
    EvaluationResult,
    JSONValue,
    OfflineEvaluations,
)


def resolve_version(evaluations: OfflineEvaluations) -> str:
    version_id = os.environ.get("POSTHOG_SCORER_VERSION_ID")
    if version_id:
        return str(UUID(version_id))
    scorer_id = os.environ.get("POSTHOG_SCORER_ID")
    if not scorer_id:
        raise ValueError(
            "Set POSTHOG_SCORER_ID or POSTHOG_SCORER_VERSION_ID, or run --create-scorer once."
        )
    scorer = evaluations.scorers.get(scorer_id)
    if scorer.kind != "boolean" or scorer.calculation != "reported":
        raise ValueError("This example requires a reported boolean scorer.")
    return scorer.current_version_id


def capital_answer(input: JSONValue) -> str:
    """A deterministic application to replace with your own model or agent."""
    if not isinstance(input, str):
        raise ValueError("The capital-city example expects string dataset inputs.")
    return {"Capital of France?": "Paris", "Capital of Italy?": "Milan"}.get(
        input, "I don't know"
    )


def exact_match_result(item: EvaluationItem, version_id: str) -> EvaluationResult:
    payload = item.to_dict()["payload"]
    if payload.get("expected_output") is None:
        return EvaluationResult(
            item=item,
            scorer_version_id=version_id,
            status="not_applicable",
            reasoning="This case has no expected answer.",
        )
    return EvaluationResult(
        item=item,
        scorer_version_id=version_id,
        value=payload["output"] == payload["expected_output"],
        reasoning="Exact comparison with the expected output",
    )


def invoice_review_items() -> list[EvaluationItem]:
    """Hand-worked controls for a structured invoice reconciliation report."""
    source = {"currency": "USD", "quoted_cents": 15000, "invoiced_cents": 14999}
    expected = {"currency": "USD", "variance_cents": -1}
    mixed_source = {
        "quote_currency": "USD",
        "invoice_currency": "EUR",
        "quoted_cents": 15000,
        "invoiced_cents": 14999,
    }
    mixed_expected = {"status": "mixed_currency", "variance_cents": None}
    return [
        EvaluationItem(
            case_key="exact", input=source, output=expected, expected_output=expected
        ),
        EvaluationItem(
            case_key="one-cent-off",
            input=source,
            output={"currency": "USD", "variance_cents": 0},
            expected_output=expected,
        ),
        EvaluationItem(
            case_key="mixed-currency",
            input=mixed_source,
            output=mixed_expected,
            expected_output=mixed_expected,
        ),
        EvaluationItem(
            case_key="missing-output",
            input=source,
            output=None,
            expected_output=expected,
        ),
    ]


def prepare_state(
    evaluations: OfflineEvaluations,
    project_id: int,
    host: str,
    *,
    dataset_id: str | None = None,
    dataset_revision: int | None = None,
    composite_version_id: str | None = None,
    suite: str = "capital",
) -> dict[str, Any]:
    version_id = resolve_version(evaluations)
    cases = [
        {
            "key": "france",
            "input": "Capital of France?",
            "output": "Paris",
            "expected": "Paris",
        },
        {
            "key": "italy",
            "input": "Capital of Italy?",
            "output": "Milan",
            "expected": "Rome",
        },
    ]
    snapshot = None
    if suite == "invoice-review":
        items = invoice_review_items()
    elif dataset_id is not None:
        snapshot = evaluations.datasets.snapshot(dataset_id, revision=dataset_revision)
        items = [
            EvaluationItem.from_dataset_item(case, output=capital_answer(case.input))
            for case in snapshot.iter_items()
        ]
    else:
        items = [
            EvaluationItem(
                case_key=case["key"],
                input=case["input"],
                output=case["output"],
                expected_output=case["expected"],
            )
            for case in cases
        ]
    results = []
    for item in items:
        if suite == "invoice-review" and item.to_dict()["payload"]["output"] is None:
            results.append(
                EvaluationResult(
                    item=item,
                    scorer_version_id=version_id,
                    status="skipped",
                    reasoning="No application output was available to score.",
                )
            )
        else:
            results.append(exact_match_result(item, version_id))
        if composite_version_id is not None:
            results.append(
                EvaluationResult(
                    item=item,
                    scorer_version_id=composite_version_id,
                    calculate=True,
                )
            )
    return {
        "project_id": project_id,
        "host": host,
        "experiment": {
            "id": str(uuid4()),
            "name": "Invoice review example"
            if suite == "invoice-review"
            else "Capital city example",
            "started_at": datetime.now(timezone.utc).isoformat(),
            "run_source": "local",
            "expected_item_count": len(items),
            "expected_result_count": len(results),
            **(
                {"dataset_revision_id": snapshot.revision_id}
                if snapshot is not None
                else {}
            ),
        },
        "items": [item.to_dict() for item in items],
        "results": [result.to_dict() for result in results],
    }


def save_state(path: Path, state: dict[str, Any]) -> None:
    # Persist identities and content before the first experiment write. Never
    # overwrite an existing run or record credentials in its state file.
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        json.dump(state, file, ensure_ascii=False, allow_nan=False, indent=2)
        file.flush()
        os.fsync(file.fileno())


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--suite",
        choices=("capital", "invoice-review"),
        default="capital",
        help="Choose a bundled synthetic evaluation suite.",
    )
    parser.add_argument(
        "--create-scorer",
        action="store_true",
        help="Create a boolean scorer once and print its IDs, then exit.",
    )
    parser.add_argument(
        "--state",
        type=Path,
        default=Path("offline-evaluation-state.json"),
        help="Create a new prepared run here, or replay the existing run exactly.",
    )
    parser.add_argument(
        "--dataset-id", help="Run the capital-city application on a PostHog dataset."
    )
    parser.add_argument(
        "--dataset-revision",
        type=int,
        help="Pin this numeric revision; defaults to latest once.",
    )
    parser.add_argument(
        "--composite-version-id",
        help="Also calculate this composite version, which must pin the configured boolean scorer version.",
    )
    args = parser.parse_args()
    if args.dataset_revision is not None and args.dataset_id is None:
        parser.error("--dataset-revision requires --dataset-id")
    if args.suite == "invoice-review" and args.dataset_id is not None:
        parser.error("--dataset-id is supported only by the capital example")
    project_id = int(os.environ["POSTHOG_PROJECT_ID"])
    host = os.environ.get("POSTHOG_HOST", "https://us.posthog.com")
    with OfflineEvaluations(
        project_id=project_id, secret_key=os.environ["POSTHOG_SECRET_KEY"], host=host
    ) as evaluations:
        if args.create_scorer:
            scorer = evaluations.scorers.create(
                name="Invoice exact match"
                if args.suite == "invoice-review"
                else "Capital exact match",
                kind="boolean",
                config=BooleanScorerConfig(
                    true_is_failure=False, true_label="Correct", false_label="Incorrect"
                ),
            )
            print(f"Scorer ID: {scorer.id}")
            print(f"Version ID: {scorer.current_version_id}")
            return

        if args.state.exists():
            state = json.loads(args.state.read_text(encoding="utf-8"))
            if state["project_id"] != project_id or state["host"] != host:
                raise ValueError(
                    "The saved run belongs to a different project or host."
                )
        else:
            state = prepare_state(
                evaluations,
                project_id,
                host,
                dataset_id=args.dataset_id,
                dataset_revision=args.dataset_revision,
                composite_version_id=args.composite_version_id,
                suite=args.suite,
            )
            save_state(args.state, state)

        items = {item["id"]: EvaluationItem.from_dict(item) for item in state["items"]}
        results = [
            EvaluationResult.from_dict(result, item=items[result["item_id"]])
            for result in state["results"]
        ]
        try:
            experiment = evaluations.create_experiment(**state["experiment"])
            receipt = experiment.upload_results(results)
            completed = experiment.complete()
        except BulkUploadError as error:
            print(
                f"Accepted {len(error.completed.chunks)} chunks; stopped at result {error.failed_index} ({error.persistence})."
            )
            print(
                f"Prepared run retained in {args.state}. Inspect the error before replaying the same file."
            )
            raise
        except EvaluationAPIError:
            print(
                f"Prepared run retained in {args.state}; the SDK has not automatically closed the experiment."
            )
            raise
        print(f"Experiment {experiment.id}: {completed.status}")
        print(
            f"Acknowledged {sum(len(chunk.results) for chunk in receipt.chunks)} results across {len(receipt.chunks)} chunks."
        )
        errors = [
            result
            for chunk in receipt.chunks
            for result in chunk.results
            if result.status == "error"
        ]
        if errors:
            print(
                f"Accepted {len(errors)} error outcomes: {[result.error_code for result in errors]}"
            )
        print(
            f"Keep {args.state} for exact replay; choose a different --state path for a new experiment."
        )


if __name__ == "__main__":
    main()
