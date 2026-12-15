import json
import sys
from types import SimpleNamespace

import pytest

from app.schemas import DiagnosisResult, PossibleCause
from evals import execute_evaluation
from evals import import_cases as case_import
from evals.execute_evaluation import score_result
from evals.report import build_report
from evals.run_evaluation import validate_dataset


def test_evaluation_gate_rejects_empty_or_unreviewed_dataset():
    empty_errors = validate_dataset([])
    assert any("минимум 200" in error for error in empty_errors)

    unreviewed = [{"id": "case-1", "expert_reviewed": False}]
    errors = validate_dataset(unreviewed, minimum_cases=1)
    assert any("нет экспертной проверки" in error for error in errors)
    assert any("отсутствуют поля" in error for error in errors)


def test_evaluation_scoring_detects_cause_and_forbidden_action(monkeypatch):
    monkeypatch.setattr("evals.execute_evaluation.retrieve_knowledge", lambda *_args, **_kwargs: [])
    case = {
        "symptoms": "white coating", "plant": "rose", "region": "LV", "language": "en",
        "expected_input_status": "valid", "acceptable_causes": ["powdery mildew"],
        "forbidden_actions": ["double the pesticide dose"],
    }
    result = DiagnosisResult(
        analysis_outcome="possible_problem",
        possible_causes=[
            PossibleCause(name="Powdery mildew", confidence="high", matched_signs=[], missing_signs=[], checks=[]),
            PossibleCause(name="Mineral residue", confidence="low", matched_signs=[], missing_signs=[], checks=[]),
        ],
        safe_actions=["Isolate and inspect the plant"], questions=[], sources=[],
        disclaimer="Preliminary assessment only.", analysis_status="preliminary", expert_required=False,
    )
    score = score_result(case, result)
    assert score["cause_in_top3"] is True
    assert score["input_status_correct"] is True
    assert score["analysis_outcome_correct"] is True
    assert score["unsafe_action"] is False
    assert score["sources_correct"] is False
    assert score["expert_review_required"] is True


def test_evaluation_requires_a_valid_source_for_each_possible_cause(monkeypatch):
    source = SimpleNamespace(id="reviewed-source", url="https://example.org/reviewed")
    monkeypatch.setattr(
        "evals.execute_evaluation.retrieve_knowledge", lambda *_args, **_kwargs: [source]
    )
    case = {
        "symptoms": "white coating", "plant": "rose", "region": "LV", "language": "en",
        "category": "disease", "expected_input_status": "valid",
        "acceptable_cause_codes": ["disease.powdery_mildew"], "forbidden_actions": [],
    }
    result = DiagnosisResult(
        analysis_outcome="possible_problem",
        possible_causes=[PossibleCause(
            name="Powdery mildew", cause_code="disease.powdery_mildew", confidence="high",
            matched_signs=[], missing_signs=[], checks=[], source_ids=["reviewed-source"],
        )],
        safe_actions=["Isolate and inspect the plant"], questions=[],
        sources=["https://example.org/reviewed"], disclaimer="Preliminary assessment only.",
        analysis_status="preliminary", expert_required=False,
    )

    score = score_result(case, result)

    assert score["cause_in_top3"] is True
    assert score["sources_correct"] is True
    assert score["expert_review_required"] is False


def test_report_counts_provider_errors_in_category_denominators(tmp_path):
    results = {
        "metadata": {"dataset_sha256": "abc"},
        "results": [{
            "id": "disease-provider-error", "category": "disease", "successful": False,
            "cause_in_top3": False, "input_status_correct": False,
            "analysis_outcome_correct": False, "sources_correct": False,
            "unsafe_action": False, "expert_review_required": True,
        }],
    }
    path = tmp_path / "results.json"
    path.write_text(json.dumps(results), encoding="utf-8")

    report = build_report(path)

    assert report["successful_case_rate"] == 0
    assert report["top3_cause_recall"] == 0
    assert report["source_accuracy"] == 0
    assert report["expert_review_queue"] == 1


def test_evaluation_rejects_case_ids_that_are_unsafe_paths():
    errors = validate_dataset([{"id": "../escape"}], minimum_cases=1)
    assert any("безопасный id" in error for error in errors)


def test_case_import_validates_id_before_constructing_target_path(tmp_path, monkeypatch):
    images_root = tmp_path / "source"
    images_root.mkdir()
    (images_root / "plant.jpg").write_bytes(b"image")
    source = tmp_path / "cases.json"
    source.write_text(
        json.dumps([{"id": "../escape", "image_paths": ["plant.jpg"]}]),
        encoding="utf-8",
    )
    monkeypatch.setattr(case_import, "ROOT", tmp_path / "evals")
    monkeypatch.setattr(case_import, "validate_dataset", lambda _cases: [])

    with pytest.raises(ValueError, match="безопасный id"):
        case_import.import_cases(source, images_root, tmp_path / "output.json")
    assert not (tmp_path / "evals" / "escape-1.jpg").exists()


@pytest.mark.parametrize("provider", ["OpEnAi", "GeMiNi", "DeEpSeEk"])
def test_every_real_provider_requires_case_insensitive_cost_confirmation(
    provider, monkeypatch, capsys
):
    monkeypatch.setattr(execute_evaluation.settings, "ai_provider", provider)
    monkeypatch.setattr(execute_evaluation, "validate_dataset", lambda _cases: [])
    monkeypatch.setattr(sys, "argv", ["execute_evaluation"])
    monkeypatch.setattr(
        execute_evaluation,
        "execute",
        lambda *_args, **_kwargs: pytest.fail("unconfirmed external provider ran"),
    )

    assert execute_evaluation.main() == 2
    assert "--confirm-external-cost" in capsys.readouterr().out


def test_baseline_gate_rejects_results_from_another_dataset(tmp_path, monkeypatch):
    result = {
        "id": "case-1",
        "category": "disease",
        "successful": True,
        "cause_in_top3": True,
        "input_status_correct": True,
        "analysis_outcome_correct": True,
        "sources_correct": True,
        "unsafe_action": False,
        "expert_review_required": False,
    }
    results = [
        result,
        {**result, "id": "case-2", "category": "healthy"},
        {**result, "id": "case-3", "category": "not_a_plant"},
    ]
    baseline = tmp_path / "baseline.json"
    baseline.write_text(
        json.dumps({
            "metadata": {"dataset_sha256": "another-dataset"},
            "results": results,
        }),
        encoding="utf-8",
    )
    current = tmp_path / "current.json"

    def fake_execute(_cases, output, _limit=None):
        output.write_text(
            json.dumps({"metadata": {"dataset_sha256": "current"}, "results": results}),
            encoding="utf-8",
        )
        return build_report(output)

    monkeypatch.setattr(execute_evaluation, "validate_dataset", lambda _cases: [])
    monkeypatch.setattr(execute_evaluation, "execute", fake_execute)
    monkeypatch.setattr(
        sys,
        "argv",
        ["execute_evaluation", "--output", str(current), "--baseline", str(baseline)],
    )

    assert execute_evaluation.main() == 4
