"""Batch evaluation and problem-statement ranking for PPTX, PPT, and PDF submissions."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
import hashlib
import html
import os
import re
from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import Any

from .deck_evaluation import (
    DECK_COMPONENT_POINTS,
    DEFAULT_SEMANTIC_TIMEOUT,
    PROPOSAL_COMPONENT_POINTS,
    ProblemStatement,
    ProblemStatementError,
    evaluate_deck,
    load_problem_statement,
    validate_problem_statement,
)
from .extractor import extract_document
from .limits import MAX_DOCUMENT_BYTES
from .ocr import run_ocr, run_page_ocr
from .problem_scraper import normalize_problem_id
from .render import render_selected_pdf_pages, render_selected_slides


SUPPORTED_INPUT_SUFFIXES = frozenset({".pdf", ".pptx", ".ppt"})
RANKING_SCHEMA_VERSION = "submission-ranking-2.0"
_PS_ID_PATTERNS = (
    re.compile(r"\bs\s*i\s*h\s*[-_:#]?\s*(\d(?:[\s_-]*\d){4,7})\b", re.IGNORECASE),
    re.compile(
        r"problem\s+statement\s+(?:id|number|no)\s*[:#\-–—]?\s*([A-Za-z0-9][A-Za-z0-9_-]*)",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bps\s+(?:id|number|no)\s*[:#\-–—]?\s*([A-Za-z0-9][A-Za-z0-9_-]*)",
        re.IGNORECASE,
    ),
)
_FILENAME_PS_PATTERN = re.compile(
    r"(?:^|[-_ ()])(?:sih|ps|problem[-_ ]?statement)[-_ ]*(\d+)(?=$|[-_ ()])",
    re.IGNORECASE,
)
_FOLDER_PS_PATTERN = re.compile(r"(?:sih|ps|problem[-_ ]?statement)[-_ ]*(\d+)", re.IGNORECASE)
BUCKETS = ((85, "A - Excellent"), (70, "B - Strong"), (55, "C - Promising"))


def convert_legacy_ppt(source: Path, destination_dir: Path) -> Path:
    """Convert a legacy binary PowerPoint file to OOXML for extraction."""
    executable = shutil.which("libreoffice") or shutil.which("soffice")
    if executable is None:
        raise RuntimeError("legacy .ppt input requires libreoffice or soffice for conversion")
    if source.stat().st_size > MAX_DOCUMENT_BYTES:
        raise ValueError("legacy .ppt file exceeds the document size limit")
    destination_dir.mkdir(parents=True, exist_ok=True)
    profile = (destination_dir / "profile").resolve().as_uri()
    try:
        subprocess.run(
            [executable, f"-env:UserInstallation={profile}", "--headless", "--norestore",
             "--convert-to", "pptx", "--outdir", str(destination_dir), str(source)],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=120,
        )
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or "conversion failed").strip()
        raise RuntimeError(f"legacy .ppt conversion failed: {detail}") from exc
    converted = destination_dir / f"{source.stem}.pptx"
    if not converted.is_file():
        raise RuntimeError("legacy .ppt conversion did not produce a .pptx file")
    return converted


@dataclass
class SubmissionResult:
    """Internal result used to write a submission report and PS leaderboard."""

    source: Path
    submission_id: str
    team: str
    ps_id: str
    problem_title: str
    status: str
    bucket: str = "REVIEW"
    rank: int | None = None
    final_score: float | None = None
    proposal_score: float | None = None
    deck_quality_score: float | None = None
    evaluation: dict[str, Any] | None = None
    evidence: dict[str, Any] | None = None
    error: str | None = None
    report_path: Path | None = None
    warnings: tuple[str, ...] = ()


def normalize_ps_id(value: Any) -> str:
    """Normalize PS labels so ``PS-26168`` and ``26168`` group together."""
    return normalize_problem_id(value)


def safe_slug(value: Any, fallback: str = "submission") -> str:
    """Create a filesystem-safe, stable name for a report directory."""
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", str(value or "")).strip("-.")
    return slug if slug not in {"", ".", ".."} else fallback


def discover_sources(
    paths: Sequence[str | Path] = (),
    input_dirs: Sequence[str | Path] = (),
    *,
    recursive: bool = True,
) -> list[Path]:
    """Discover supported PPTX/PPT/PDF files from explicit paths and directories."""
    candidates: list[Path] = []
    for raw in [*paths, *input_dirs]:
        path = Path(raw).expanduser().resolve()
        if not path.exists():
            raise FileNotFoundError(f"submission path does not exist: {path}")
        if path.is_file():
            if path.suffix.casefold() not in SUPPORTED_INPUT_SUFFIXES:
                raise ValueError(f"unsupported submission type: {path}")
            candidates.append(path)
            continue
        iterator: Iterable[Path] = path.rglob("*") if recursive else path.glob("*")
        candidates.extend(
            item.resolve()
            for item in iterator
            if item.is_file() and item.suffix.casefold() in SUPPORTED_INPUT_SUFFIXES
        )
    unique = {item for item in candidates}
    if not unique:
        raise ValueError("no .pptx, .ppt, or .pdf submissions were found")
    return sorted(unique, key=lambda item: str(item).casefold())


def infer_ps_id(report: Any, source: str | Path) -> str:
    """Use the evidence only if the slide, name and labeled folder agree."""
    path = Path(source)
    text = _report_text(report)
    candidates: dict[str, str] = {}
    for pattern in _PS_ID_PATTERNS:
        match = pattern.search(text)
        if match:
            value = match.group(1)
            if pattern is _PS_ID_PATTERNS[0]:
                value = re.sub(r"[\s_-]+", "", value)
            candidates["slide"] = normalize_ps_id(value)
            break
    filename_match = _FILENAME_PS_PATTERN.search(path.stem)
    if filename_match:
        candidates["filename"] = normalize_ps_id(filename_match.group(1))
    folder_match = _FOLDER_PS_PATTERN.fullmatch(path.parent.name)
    if folder_match:
        candidates["folder"] = normalize_ps_id(folder_match.group(1))
    if len(set(candidates.values())) > 1:
        details = ", ".join(f"{kind}={value}" for kind, value in candidates.items())
        raise ProblemStatementError(f"conflicting problem IDs ({details}); confirm the intended problem before scoring")
    return next(iter(candidates.values()), "UNASSIGNED")


def bucket_for_score(score: float | None) -> str:
    """Return a stable absolute bucket; unavailable scores remain human review."""
    if score is None:
        return "REVIEW"
    return next((label for threshold, label in BUCKETS if score >= threshold), "D - Needs work")


def assign_ranks(results: Sequence[SubmissionResult]) -> list[SubmissionResult]:
    """Assign ranks only to scored submissions, grouped by normalized PS ID."""
    grouped: dict[str, list[SubmissionResult]] = {}
    for result in results:
        result.bucket = bucket_for_score(result.final_score)
        result.rank = None
        grouped.setdefault(result.ps_id, []).append(result)
    for group in grouped.values():
        scored = sorted(
            (item for item in group if item.final_score is not None and item.status != "failed"),
            key=lambda item: (
                -float(item.final_score or 0.0),
                -float(item.proposal_score or 0.0),
                -float(item.deck_quality_score or 0.0),
                item.submission_id.casefold(),
            ),
        )
        previous = None
        rank = 0
        for position, item in enumerate(scored, 1):
            key = (item.final_score, item.proposal_score, item.deck_quality_score)
            if key != previous:
                rank = position
            item.rank = rank
            previous = key
    return list(results)


def render_evaluation_markdown(result: SubmissionResult) -> str:
    """Render a concise, evidence-backed scorecard for one submission."""
    lines = [
        "# Deck Evaluation Report",
        "",
        "## Submission",
        "",
        f"- Source: `{_one_line(result.source.name)}`",
        f"- Submission: `{result.submission_id}`",
        f"- Team: `{_one_line(result.team)}`",
        f"- Problem statement: `{result.ps_id}`",
        f"- Problem title: {_one_line(result.problem_title or 'Unavailable')}",
        f"- Rank: `{result.rank if result.rank is not None else 'REVIEW'}`",
        f"- Bucket: `{result.bucket}`",
        f"- Status: `{result.status}`",
        "",
    ]
    if result.error:
        lines.extend(["## Processing Status", "", f"- Error: {_one_line(result.error)}", ""])

    evaluation = result.evaluation or {}
    if evaluation:
        lines.extend([
            f"- Rubric: `{evaluation.get('rubric_version', 'unknown')}`",
            f"- Evaluation fingerprint: `{evaluation.get('evaluation_fingerprint', 'unavailable')}`",
            "",
        ])
    scores = evaluation.get("scores") if isinstance(evaluation, Mapping) else None
    lines.extend(_scorecard_sections(evaluation, scores if isinstance(scores, Mapping) else {}))

    findings = evaluation.get("findings", {}) if isinstance(evaluation, Mapping) else {}
    if not isinstance(findings, Mapping):
        findings = {}
    lines.extend(_finding_section("Top Strengths", findings.get("strengths", []), limit=3))
    lines.extend(
        _finding_section(
            "Main Deductions",
            [*findings.get("weaknesses", []), *findings.get("ambiguous_points", [])],
            limit=3,
        )
    )
    if isinstance(evaluation, Mapping):
        quality_penalty = evaluation.get("quality_penalty")
        if isinstance(quality_penalty, Mapping):
            lines.extend(
                [
                    "## Additional Quality Penalty",
                    "",
                    f"- Points: `{_display_number(quality_penalty.get('points'), '0')}`",
                    f"- Basis: {_one_line(quality_penalty.get('reason', 'Not assessed.'))}",
                    "",
                ]
            )
        lines.extend(_verdict_section(result, evaluation, findings))
    lines.extend(["## Evidence Coverage", ""])
    for label, value in (result.evidence or {}).items():
        lines.append(f"- {label}: `{value}`")
    if not result.evidence:
        lines.append("- No evidence summary was produced.")
    lines.append("")
    if result.warnings:
        lines.extend(["## Processing Warnings", "", *(f"- {_one_line(item)}" for item in result.warnings), ""])
    return "\n".join(lines)


def _scorecard_sections(evaluation: Mapping[str, Any], scores: Mapping[str, Any]) -> list[str]:
    lines = ["## Scorecard", ""]
    final = scores.get("final") if isinstance(scores.get("final"), Mapping) else {}
    proposal = scores.get("proposal_strength") if isinstance(scores.get("proposal_strength"), Mapping) else {}
    deck = scores.get("deck_quality") if isinstance(scores.get("deck_quality"), Mapping) else {}
    final_score = _finite_value(final.get("score"))
    proposal_points = _finite_value(proposal.get("points"))
    deck_points = _finite_value(deck.get("points"))
    if final_score is None:
        lines.append("- Final score: `REVIEW` (a complete weighted score was not available)")
    else:
        lines.append(
            f"- Final score: `{final_score:.2f}/100` "
            f"(proposal `{proposal_points:.2f}/70` + deck `{deck_points:.2f}/30`)"
        )
    if final_score is None and deck_points is not None:
        lines.append(f"- Deck quality: `{deck_points:.2f}/30`")
    lines.append("")
    lines.extend(["| Metric | Score | Points | Slides | Basis | Missing evidence |", "| --- | ---: | ---: | --- | --- | --- |"])
    point_maps = (
        (proposal, PROPOSAL_COMPONENT_POINTS),
        (deck, DECK_COMPONENT_POINTS),
    )
    for group, point_map in point_maps:
        components = group.get("components") if isinstance(group.get("components"), Mapping) else {}
        for key, maximum in point_map.items():
            record = components.get(key) if isinstance(components.get(key), Mapping) else {}
            score = _finite_value(record.get("score"))
            points = score * maximum / 100.0 if score is not None else None
            basis = record.get("explanation") or "Not assessed."
            slides = ", ".join(map(str, record.get("evidence_slides", ()))) or "—"
            missing = "; ".join(map(str, record.get("missing_evidence", ()))) or "—"
            lines.append(
                f"| {_table_text(key.replace('_', ' ').capitalize())} | "
                f"{_display_number(score, 'REVIEW')}/100 | {_display_number(points, 'N/A')}/{maximum:g} | "
                f"{slides} | {_table_text(_brief(basis))} | {_table_text(_brief(missing, 400))} |"
            )
    penalty = evaluation.get("quality_penalty")
    if isinstance(penalty, Mapping):
        penalty_points = _finite_value(penalty.get("points"))
        if penalty_points:
            slides = ", ".join(map(str, penalty.get("evidence_slides", ()))) or "—"
            lines.append(f"| Additional deck-quality penalty | - | -{penalty_points:g} | {slides} | {_table_text(_brief(penalty.get('reason', '')))} | — |")
    lines.append("")
    return lines


def _verdict_section(
    result: SubmissionResult,
    evaluation: Mapping[str, Any],
    findings: Mapping[str, Any],
) -> list[str]:
    final = evaluation.get("scores", {}).get("final", {}) if isinstance(evaluation.get("scores"), Mapping) else {}
    score = result.final_score if result.final_score is not None else (_finite_value(final.get("score")) if isinstance(final, Mapping) else None)
    deductions = [
        item
        for item in [*findings.get("weaknesses", []), *findings.get("ambiguous_points", [])]
        if isinstance(item, Mapping)
    ]
    if score is None:
        sentence = "The submission remains in REVIEW because a complete numeric score was unavailable."
    elif deductions:
        first = _one_line(deductions[0].get("detail", ""))
        sentence = f"The submission scored {score:.2f}/100; the main limiting factor is {first}."
    else:
        sentence = f"The submission scored {score:.2f}/100 with no material deduction identified in the supplied evidence."
    return ["## Verdict", "", f"- {sentence}", ""]


def render_ranking_markdown(results: Sequence[SubmissionResult]) -> str:
    """Render a PS-grouped leaderboard without exposing intermediate JSON."""
    lines = ["# Submission Ranking", "", f"- Ranking schema: `{RANKING_SCHEMA_VERSION}`", ""]
    grouped: dict[str, list[SubmissionResult]] = {}
    for result in results:
        grouped.setdefault(result.ps_id, []).append(result)
    for ps_id in sorted(grouped):
        group = sorted(
            grouped[ps_id],
            key=lambda item: (
                item.rank is None,
                item.rank if item.rank is not None else 10**9,
                item.submission_id.casefold(),
            ),
        )
        title = next((item.problem_title for item in group if item.problem_title), "Unavailable")
        lines.extend(
            [
                f"## Problem Statement `{ps_id}`",
                "",
                f"- Title: {_one_line(title)}",
                "",
                "| Rank | Submission | Team | Bucket | Score | Deck /30 | Status |",
                "| ---: | --- | --- | --- | ---: | ---: | --- |",
            ]
        )
        scoring_sources = {
            (item.evidence or {}).get("Deck scoring source") for item in group if item.final_score is not None
        } - {None}
        if len(scoring_sources) > 1:
            lines[-2:-2] = ["- Deck-quality evidence differs across submissions: some use rendered review, others native geometry.", ""]
        for item in group:
            rank = str(item.rank) if item.rank is not None else "REVIEW"
            score = f"{item.final_score:.2f}" if item.final_score is not None else "N/A"
            deck_points = f"{item.deck_quality_score * 0.3:.2f}" if item.deck_quality_score is not None else "N/A"
            lines.append(
                f"| {rank} | {_table_text(item.submission_id)} | {_table_text(item.team)} | "
                f"{_table_text(item.bucket)} | {score} | {deck_points} | {_table_text(item.status)} |"
            )
        lines.append("")
    if not results:
        lines.append("No submissions were evaluated.\n")
    return "\n".join(lines)


def rank_submissions(
    sources: Sequence[str | Path] = (),
    output_dir: str | Path = Path("evidence"),
    *,
    problem: ProblemStatement | Mapping[str, Any] | str | Path | None = None,
    problem_resolver: Callable[[str], ProblemStatement] | None = None,
    native_only: bool = False,
    skip_render: bool = False,
    skip_ocr: bool = False,
    enable_semantic: bool = False,
    skip_semantic: bool = False,
    aurochs_root: str | Path | None = None,
    pdf_render_dpi: int = 144,
    render_cache_dir: str | Path | None = None,
    ocr_cache_dir: str | Path | None = None,
    semantic_cache_dir: str | Path | None = None,
    semantic_timeout: float = DEFAULT_SEMANTIC_TIMEOUT,
    fresh_semantic: bool = False,
    progress: Callable[[int, int, Path], None] | None = None,
) -> list[SubmissionResult]:
    """Evaluate, rank, bucket, and write Markdown-only submission outputs."""
    if problem is not None and problem_resolver is not None:
        raise ValueError("provide either problem or problem_resolver, not both")
    single_problem = _coerce_problem(problem) if problem is not None else None
    if single_problem is None and problem_resolver is None:
        raise ProblemStatementError("a problem statement or problem resolver is required")
    if not sources:
        raise ValueError("at least one submission is required")
    if _finite_value(semantic_timeout) is None or semantic_timeout <= 0:
        raise ValueError("semantic timeout must be finite and positive")
    if not isinstance(pdf_render_dpi, int) or isinstance(pdf_render_dpi, bool) or not 1 <= pdf_render_dpi <= 600:
        raise ValueError("PDF render DPI must be an integer between 1 and 600")
    output_root = Path(output_dir).expanduser().resolve()
    output_root.mkdir(parents=True, exist_ok=True)
    results: list[SubmissionResult] = []

    unique_sources = list(dict.fromkeys(Path(item).expanduser().resolve() for item in sources))
    total = len(unique_sources)
    for index, source in enumerate(unique_sources, 1):
        if progress is not None:
            progress(index, total, source)
        result = _process_submission(
            source,
            single_problem=single_problem,
            problem_resolver=problem_resolver,
            native_only=native_only,
            skip_render=skip_render,
            skip_ocr=skip_ocr,
            enable_semantic=enable_semantic,
            skip_semantic=skip_semantic,
            aurochs_root=aurochs_root,
            pdf_render_dpi=pdf_render_dpi,
            render_cache_dir=render_cache_dir,
            ocr_cache_dir=ocr_cache_dir,
            semantic_cache_dir=semantic_cache_dir,
            semantic_timeout=semantic_timeout,
            fresh_semantic=fresh_semantic,
        )
        report_dir = output_root / safe_slug(result.ps_id, "UNASSIGNED") / safe_slug(result.submission_id)
        report_dir.mkdir(parents=True, exist_ok=True)
        result.report_path = report_dir / "report.md"
        results.append(result)

    assign_ranks(results)
    for result in results:
        if result.report_path:
            result.report_path.write_text(render_evaluation_markdown(result), encoding="utf-8")
    (output_root / "ranking.md").write_text(render_ranking_markdown(results), encoding="utf-8")
    return results


def _process_submission(
    source: Path,
    *,
    single_problem: ProblemStatement | None,
    problem_resolver: Callable[[str], ProblemStatement] | None,
    native_only: bool,
    skip_render: bool,
    skip_ocr: bool,
    enable_semantic: bool,
    skip_semantic: bool,
    aurochs_root: str | Path | None,
    pdf_render_dpi: int,
    render_cache_dir: str | Path | None,
    ocr_cache_dir: str | Path | None,
    semantic_cache_dir: str | Path | None,
    semantic_timeout: float,
    fresh_semantic: bool,
) -> SubmissionResult:
    source_id = hashlib.sha256(os.fsencode(source)).hexdigest()[:16]
    fallback_id = f"{safe_slug(source.stem)[:100]}-{source_id}"
    team = source.stem
    ps_key = normalize_ps_id(single_problem.id) if single_problem else "UNASSIGNED"
    problem_title = single_problem.title if single_problem else "Unavailable"
    try:
        with tempfile.TemporaryDirectory(prefix="pptx-forensics-ranking-") as temporary:
            evidence_dir = Path(temporary) / "evidence"
            document = convert_legacy_ppt(source, Path(temporary) / "converted") if source.suffix.casefold() == ".ppt" else source
            # Do not write the full forensic bundle only to delete it. The
            # render stage writes its own working files when it is requested.
            report = extract_document(
                document, include_native_diagrams=False, include_diagnostics=False, include_convenience=False,
            )
            slides = _slide_numbers(report)
            rendered_dir = evidence_dir / "rendered"
            scanned_pages = [
                slide["number"] for slide in report.canonical.slides
                if not any(str(text).strip() for text in slide.get("text", []))
            ] if report.canonical and report.convenience.get("adapter") == "pdf" else []
            render_pages = slides if enable_semantic and not skip_semantic else scanned_pages if not skip_ocr else []
            if render_pages and not native_only and not skip_render:
                _safe_stage(
                    report, "rendering",
                    lambda: _render(report, document, evidence_dir, render_pages, aurochs_root, pdf_render_dpi, render_cache_dir),
                )
            if not native_only and not skip_ocr:
                if scanned_pages and not skip_render:
                    _safe_stage(report, "page OCR", lambda: run_page_ocr(report, rendered_dir, cache_dir=ocr_cache_dir))
                recovered = {
                    item["slide_id"] for item in report.canonical.ocr_evidence
                    if item.get("value", {}).get("type") == "rendered_page_ocr"
                    and item.get("status") == "verified" and item.get("value", {}).get("text")
                } if report.canonical else set()
                asset_slides = [number for number in slides if f"slide-{number:02d}" not in recovered]
                if asset_slides:
                    _safe_stage(report, "OCR", lambda: run_ocr(report, document, slides=asset_slides, cache_dir=ocr_cache_dir))
            problem_error = None
            if not single_problem:
                try:
                    ps_key = infer_ps_id(report, source)
                    if ps_key == "UNASSIGNED":
                        raise ProblemStatementError("no problem ID found in slide text, filename, or labeled folder")
                    if problem_resolver is None:
                        raise ProblemStatementError("no problem resolver is configured")
                    selected_problem = problem_resolver(ps_key)
                    ps_key = normalize_ps_id(selected_problem.id)
                except ProblemStatementError as exc:
                    problem_error = str(exc)
                    selected_problem = None
            else:
                selected_problem = single_problem
            problem_title = selected_problem.title if selected_problem else "Unavailable"
            semantic_requested = enable_semantic and not skip_semantic and selected_problem is not None
            evaluation = evaluate_deck(
                report,
                selected_problem,
                render_dir=rendered_dir,
                semantic_cache_dir=semantic_cache_dir,
                semantic_timeout=semantic_timeout,
                enable_semantic=semantic_requested,
                skip_semantic=skip_semantic,
                fresh_semantic=fresh_semantic,
                deck_only=selected_problem is None,
            )
            final_score = _score(evaluation, ("final_score",))
            proposal_score = _score(evaluation, ("scores", "proposal_strength", "score"))
            deck_quality_score = _score(evaluation, ("scores", "deck_quality", "score"))
            evidence = _evidence_summary(report, evaluation)
            digest = report.source_sha256[:8]
            if document != source:
                source_hash = hashlib.sha256()
                with source.open("rb") as stream:
                    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                        source_hash.update(chunk)
                digest = source_hash.hexdigest()[:8]
            submission_id = f"{fallback_id}-{digest}"
            semantic = evaluation["semantic"]
            warnings = list(report.warnings)
            for key in ("error", "cache_warning"):
                if semantic.get(key) and (key != "error" or semantic.get("status") != "not_requested"):
                    warnings.append(str(semantic[key]))
            return SubmissionResult(
                source=source,
                submission_id=submission_id,
                team=team,
                ps_id=ps_key,
                problem_title=problem_title,
                status="scored" if final_score is not None else "review",
                final_score=final_score,
                proposal_score=proposal_score,
                deck_quality_score=deck_quality_score,
                evaluation=evaluation,
                evidence=evidence,
                error=problem_error,
                warnings=tuple(dict.fromkeys(warnings)),
            )
    except Exception as exc:
        return SubmissionResult(
            source=source,
            submission_id=fallback_id,
            team=team,
            ps_id=ps_key,
            problem_title=problem_title,
            status="failed",
            error=str(exc),
        )


def _coerce_problem(value: ProblemStatement | Mapping[str, Any] | str | Path | None) -> ProblemStatement | None:
    if value is None:
        return None
    if isinstance(value, (str, Path)):
        return load_problem_statement(value)
    return validate_problem_statement(value)


def _report_text(report: Any) -> str:
    canonical = getattr(report, "canonical", None)
    if canonical is not None:
        values = [text for slide in canonical.slides for text in slide.get("text", [])]
        values += [
            item["value"]["text"] for item in canonical.ocr_evidence
            if item.get("value", {}).get("type") == "rendered_page_ocr" and item.get("status") == "verified"
            and (item.get("confidence") or 0) >= 0.75 and item["value"].get("text")
        ]
        if values:
            return "\n".join(str(value) for value in values)
    slides = getattr(report, "slides", [])
    return "\n".join(str(value) for slide in slides for value in getattr(slide, "text", []))


def _slide_numbers(report: Any) -> list[int]:
    canonical = getattr(report, "canonical", None)
    if canonical is None:
        return []
    return sorted(
        int(item["number"])
        for item in canonical.slides
        if isinstance(item, Mapping) and isinstance(item.get("number"), int) and not isinstance(item.get("number"), bool)
    )


def _render(
    report: Any,
    source: Path,
    evidence_dir: Path,
    slides: Sequence[int],
    aurochs_root: str | Path | None,
    pdf_render_dpi: int,
    render_cache_dir: str | Path | None,
) -> None:
    if getattr(report, "convenience", {}).get("adapter") == "pdf":
        render_selected_pdf_pages(
            report,
            source,
            evidence_dir,
            slides,
            cache_dir=render_cache_dir,
            dpi=pdf_render_dpi,
        )
    else:
        render_selected_slides(
            report,
            source,
            evidence_dir,
            slides,
            renderer_root=aurochs_root,
            cache_dir=render_cache_dir,
            rasterize=True,
        )


def _safe_stage(report: Any, name: str, operation: Callable[[], Any]) -> None:
    try:
        operation()
    except Exception as exc:
        warnings = getattr(report, "warnings", None)
        if isinstance(warnings, list):
            warnings.append(f"Batch {name} failed: {exc}")


def _score(value: Mapping[str, Any], path: Sequence[str]) -> float | None:
    current: Any = value
    for key in path:
        if not isinstance(current, Mapping):
            return None
        current = current.get(key)
    try:
        number = float(current)
    except (TypeError, ValueError):
        return None
    return number if number == number and abs(number) != float("inf") else None


def _evidence_summary(report: Any, evaluation: Mapping[str, Any]) -> dict[str, Any]:
    canonical = getattr(report, "canonical", None)
    if canonical is None:
        return {}
    rendered = sum(
        1
        for item in canonical.rendered_evidence
        if isinstance(item, Mapping) and item.get("status") == "verified"
        and isinstance(item.get("value"), Mapping) and item["value"].get("type") == "rendered_slide"
    )
    diagrams = sum(
        1
        for item in canonical.rendered_evidence
        if "diagram" in str(item.get("value", {}).get("type", "")).casefold()
    )
    evidence_dict = {
        "Native objects": len(canonical.objects),
        "Native assets": len(canonical.assets),
        "Rendered slides": rendered,
        "OCR records": len(canonical.ocr_evidence),
        "Diagram records": diagrams,
        "Vision records": len(canonical.vision_evidence),
        "External links": len(evaluation.get("deck", {}).get("links", [])) if isinstance(evaluation.get("deck"), Mapping) else 0,
        "Warnings": len(getattr(report, "warnings", [])),
    }
    evidence_dict["Semantic status"] = evaluation.get("semantic", {}).get("status", "unavailable")
    evidence_dict["Deck scoring source"] = evaluation.get("scores", {}).get("deck_quality", {}).get("scoring_source", "unavailable")
    return evidence_dict


def _finding_section(title: str, findings: Any, *, limit: int | None = None) -> list[str]:
    lines = [f"## {title}", ""]
    if not isinstance(findings, list) or not findings:
        lines.append("- None reported.")
        lines.append("")
        return lines
    rendered = 0
    for finding in findings:
        if not isinstance(finding, Mapping):
            continue
        label = _one_line(finding.get("title", "Finding"))
        detail = _one_line(finding.get("detail", ""))
        evidence = finding.get("evidence_slides")
        suffix = f"; slides: {', '.join(str(item) for item in evidence)}" if isinstance(evidence, list) and evidence else ""
        lines.append(f"- **{label}**: {detail}{suffix}")
        rendered += 1
        if limit is not None and rendered >= limit:
            break
    lines.append("")
    return lines


def _one_line(value: Any) -> str:
    return html.escape(" ".join(str(value or "").split()), quote=False).replace("|", "\\|").replace("`", "&#96;")


def _brief(value: Any, limit: int = 180) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def _table_text(value: Any) -> str:
    return _one_line(value)


def _finite_number(value: Any) -> bool:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return False
    return number == number and abs(number) != float("inf")


def _finite_value(value: Any) -> float | None:
    return float(value) if _finite_number(value) else None


def _display_number(value: Any, fallback: str) -> str:
    number = _finite_value(value)
    return f"{number:.2f}" if number is not None else fallback
