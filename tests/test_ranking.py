from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import json
import shutil
import subprocess

import pytest

from pptx_forensics.deck_evaluation import ProblemStatementError
from pptx_forensics.rank_cli import main as rank_cli_main
from pptx_forensics.ranking import (
    SubmissionResult,
    assign_ranks,
    bucket_for_score,
    convert_legacy_ppt,
    discover_sources,
    infer_ps_id,
    rank_submissions,
    render_evaluation_markdown,
    render_ranking_markdown,
)
from test_extractor import _feature_package


PROBLEM = {
    "id": "26168", "title": "Practical guidance", "description": "Build a helpful workflow.",
    "requirements": [{"id": "r1", "description": "Explain the implementation.", "weight": 1}],
}


def test_discover_sources_finds_only_supported_submission_types(tmp_path: Path) -> None:
    root = tmp_path / "submissions"
    nested = root / "nested"
    nested.mkdir(parents=True)
    (root / "one.pdf").write_bytes(b"pdf")
    (nested / "two.PPTX").write_bytes(b"pptx")
    (root / "three.ppt").write_bytes(b"ppt")
    (root / "notes.txt").write_text("ignore", encoding="utf-8")

    assert discover_sources(input_dirs=[root]) == [
        (nested / "two.PPTX").resolve(),
        (root / "one.pdf").resolve(),
        (root / "three.ppt").resolve(),
    ]


def test_infer_ps_id_reads_official_id_tokens_from_document_text() -> None:
    report = SimpleNamespace(slides=[SimpleNamespace(text=["SIH 2025; official reference: SIH26168"])])

    assert infer_ps_id(report, "team-submission.pdf") == "26168"


def test_infer_ps_id_handles_line_breaks_inside_official_id() -> None:
    report = SimpleNamespace(slides=[SimpleNamespace(text=["Problem Statement ID – SIH2\n6013"])])

    assert infer_ps_id(report, "team-submission.pdf") == "26013"

    spaced = SimpleNamespace(slides=[SimpleNamespace(text=["Problem Statement ID – S I H 2 6 0 8 1"])])
    assert infer_ps_id(spaced, "team-submission.pdf") == "26081"


def test_bucket_thresholds_and_rank_order_are_deterministic() -> None:
    assert bucket_for_score(85) == "A - Excellent"
    assert bucket_for_score(70) == "B - Strong"
    assert bucket_for_score(55) == "C - Promising"
    assert bucket_for_score(None) == "REVIEW"

    results = [
        SubmissionResult(Path("a.pdf"), "team-a", "A", "26168", "PS", "scored", final_score=80, proposal_score=70, deck_quality_score=90),
        SubmissionResult(Path("b.pdf"), "team-b", "B", "26168", "PS", "scored", final_score=90, proposal_score=70, deck_quality_score=80),
        SubmissionResult(Path("c.pdf"), "team-c", "C", "26168", "PS", "review"),
    ]

    assign_ranks(results)

    assert [(item.submission_id, item.rank, item.bucket) for item in results] == [
        ("team-a", 2, "B - Strong"),
        ("team-b", 1, "A - Excellent"),
        ("team-c", None, "REVIEW"),
    ]


def test_final_reports_are_concise_scorecards() -> None:
    result = SubmissionResult(
        Path("submission.pdf"),
        "team-submission",
        "Team",
        "26168",
        "Custom navigation PS",
        "scored",
        bucket="A - Excellent",
        rank=1,
        evaluation={
            "findings": {
                "strengths": [{"title": "Clear approach", "detail": "The approach is explained.", "evidence_slides": [2]}],
                "weaknesses": [],
                "ambiguous_points": [],
            }
        },
        evidence={"Native objects": 10},
    )

    report = render_evaluation_markdown(result)

    assert "## Scorecard" in report
    assert "## Verdict" in report
    assert "## Overall Result" not in report
    assert "Clear approach" in report
    assert "Native objects" in report


def test_final_reports_do_not_replace_authoritative_scorecard_with_reviewer_critique() -> None:
    result = SubmissionResult(
        Path("submission.pdf"),
        "team-submission",
        "Team",
        "26168",
        "Custom navigation PS",
        "scored",
        evaluation={
            "review": {
                "area_reviews": [
                    {
                        "area": area,
                        "rating": 8,
                        "reason": "Evidence is present.",
                        "evidence_slides": [1],
                        "missing_evidence": [],
                    }
                    for area in (
                        "fit_to_problem",
                        "technical_approach",
                        "validation_presented",
                        "differentiation",
                        "presentation",
                    )
                ],
                "strengths": [{"point": "Coherent approach.", "evidence_slides": [1]}],
                "risks": [{"title": "Validation gap", "detail": "More trials needed.", "evidence_slides": [1]}],
                "next_evidence": ["Show an unseen-device trial."],
                "decision": "needs_revision",
                "limitations": ["External links were not inspected."],
            }
        },
    )

    report = render_evaluation_markdown(result)

    assert "## Scorecard" in report
    assert "## Verdict" in report
    assert "## Area Review" not in report
    assert "## What Prevents a Higher Score" not in report


def test_ranking_report_groups_problem_statements() -> None:
    result = SubmissionResult(Path("a.pdf"), "team-a", "A", "26168", "Custom PS", "review")

    ranking = render_ranking_markdown([result])

    assert "# Submission Ranking" in ranking
    assert "## Problem Statement `26168`" in ranking
    assert "| REVIEW | team-a | A | REVIEW | N/A | N/A | review |" in ranking



def test_exact_ties_share_a_rank() -> None:
    rows = [SubmissionResult(Path(f"{i}.pdf"), str(i), str(i), "1", "PS", "scored", final_score=score)
            for i, score in enumerate((80, 80, 70))]
    assert [row.rank for row in assign_ranks(rows)] == [1, 1, 3]


def test_problem_inference_accepts_folder_or_filename_and_rejects_conflicts() -> None:
    empty = SimpleNamespace(slides=[])
    assert infer_ps_id(empty, "SIH26168.pdf") == "26168"
    assert infer_ps_id(empty, "SIH26168/team.pdf") == "26168"
    report = SimpleNamespace(slides=[SimpleNamespace(text=["Problem Statement ID: SIH26168"])])
    with pytest.raises(ProblemStatementError, match="conflicting problem IDs"):
        infer_ps_id(report, "SIH26169/team.pdf")


def test_batch_offline_unique_scorecards_and_stable_scoring(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "must-not-be-used")
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: pytest.fail("network called in offline mode"))
    one, two = (tmp_path / name / "same.pptx" for name in ("first", "second"))
    one.parent.mkdir()
    two.parent.mkdir()
    _feature_package(one)
    two.write_bytes(one.read_bytes())

    results = rank_submissions([one, two, one], tmp_path / "reports", problem=PROBLEM, native_only=True)
    rerun = rank_submissions([one], tmp_path / "rerun", problem=PROBLEM, native_only=True)

    assert len(results) == 2
    assert results[0].report_path != results[1].report_path
    assert all(row.report_path.is_file() and row.status == "review" for row in results)
    assert results[0].evaluation["evaluation_fingerprint"] == rerun[0].evaluation["evaluation_fingerprint"]
    assert results[0].evaluation["semantic"]["status"] == "not_requested"
    markdown = results[0].report_path.read_text()
    assert "| Slides |" in markdown
    assert "Rubric:" in markdown


def test_conflicting_batch_problem_id_does_not_invoke_a_resolver_or_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    input_dir = tmp_path / "SIH26169"
    input_dir.mkdir()
    source = input_dir / "Team.pptx"
    _feature_package(source)
    monkeypatch.setattr("pptx_forensics.ranking._report_text", lambda report: "Problem Statement ID: SIH26168")
    rows = rank_submissions(
        [source], tmp_path / "output", enable_semantic=True, native_only=True,
        problem_resolver=lambda key: pytest.fail("the conflict was ignored"),
    )
    assert rows[0].status == "review"
    assert rows[0].final_score is None
    assert rows[0].deck_quality_score is not None
    assert "conflicting problem IDs" in rows[0].report_path.read_text()


@pytest.mark.parametrize("flag", ["--adjustments", "--ps-id", "--excellent-threshold", "--missing-evidence-penalty"])
def test_no_scoring_override_flags(tmp_path: Path, flag: str) -> None:
    with pytest.raises(SystemExit, match="2"):
        rank_cli_main(["--problem", str(tmp_path / "problem.json"), flag, "1"])


def test_cli_returns_failure_after_writing_all_scorecards(tmp_path: Path) -> None:
    source = tmp_path / "broken.pptx"
    source.write_bytes(b"not a PowerPoint file")
    valid = tmp_path / "valid.pptx"
    _feature_package(valid)
    problem = tmp_path / "problem.json"
    problem.write_text(json.dumps(PROBLEM))
    out = tmp_path / "reports"
    assert rank_cli_main([str(source), str(valid), "--problem", str(problem), "--output-dir", str(out), "--native-only"]) == 1
    assert len(list(out.rglob("report.md"))) == 2
    assert (out / "ranking.md").is_file()


@pytest.mark.skipif(not (shutil.which("libreoffice") or shutil.which("soffice")), reason="LibreOffice is not installed")
def test_legacy_ppt_can_be_converted_and_ranked_offline(tmp_path: Path) -> None:
    pytest.importorskip("pptx")
    from pptx import Presentation

    source = tmp_path / "example.pptx"
    d = Presentation()
    slide = d.slides.add_slide(d.slide_layouts[0])
    slide.shapes.title.text = "Legacy presentation"
    d.save(source)
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    exe = shutil.which("libreoffice") or shutil.which("soffice")
    subprocess.run(
        [exe, f"-env:UserInstallation={(tmp_path / 'test-profile').as_uri()}", "--headless",
         "--convert-to", "ppt:MS PowerPoint 97", "--outdir", str(legacy), str(source)],
        check=True, timeout=90, capture_output=True,
    )
    legacy_ppt = legacy / "example.ppt"
    assert legacy_ppt.is_file()
    assert convert_legacy_ppt(legacy_ppt, tmp_path / "converted").is_file()
    result = rank_submissions([legacy_ppt], tmp_path / "reports", problem=PROBLEM, native_only=True)[0]
    assert result.status == "review"
    assert result.final_score is None
    assert result.deck_quality_score is not None
