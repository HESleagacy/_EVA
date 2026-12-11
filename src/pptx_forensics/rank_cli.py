"""Command-line interface for batch submission ranking."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys
from typing import Any

from .config import load_dotenv
from .deck_evaluation import DEFAULT_SEMANTIC_TIMEOUT, ProblemStatementError, load_problem_statement
from .problem_scraper import DEFAULT_SIH_PROBLEM_URL, OfficialProblemScraper
from .ranking import (
    discover_sources,
    normalize_ps_id,
    rank_submissions,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Process local document submissions sequentially and rank them by problem statement"
    )
    parser.add_argument("sources", nargs="*", type=Path, help="specific .pptx/.ppt/.pdf files; defaults to the submissions folder")
    parser.add_argument(
        "--input-dir",
        action="append",
        type=Path,
        help="directory containing submissions; defaults to ./submissions and may be repeated",
    )
    problem_group = parser.add_mutually_exclusive_group(required=True)
    problem_group.add_argument("--problem", type=Path, help="one weighted problem JSON applied to every submission")
    problem_group.add_argument("--problem-dir", type=Path, help="directory of weighted problem JSON files keyed by ID")
    problem_group.add_argument("--sih", action="store_true", help="allow fetching the public SIH problem catalogue")
    parser.add_argument(
        "--sih-url",
        help="official problem-statement page used with --sih",
    )
    parser.add_argument(
        "--problem-cache-dir",
        type=Path,
        default=Path(".cache/problem-statements"),
        help="local cache for the deterministic official problem-page scrape",
    )
    parser.add_argument("--sih-timeout", type=float, default=20.0, help="official problem-page request timeout in seconds")
    parser.add_argument("--refresh-problems", action="store_true", help="refresh the official problem-page cache")
    parser.add_argument("--output-dir", type=Path, default=Path("evidence"), help="local Markdown output directory")
    parser.add_argument("--no-recursive", action="store_true", help="do not scan input directories recursively")
    parser.add_argument("--native-only", action="store_true", help="skip rendering and OCR; retain native layout scoring")
    parser.add_argument("--skip-render", action="store_true", help="skip slide/page rendering")
    parser.add_argument("--skip-ocr", action="store_true", help="skip OCR")
    cloud = parser.add_mutually_exclusive_group()
    cloud.add_argument("--gemini", action="store_true", help="allow sending extracted text and selected slide images to Gemini")
    cloud.add_argument("--skip-semantic", action="store_true", help="explicitly disable cloud scoring (the default)")
    parser.add_argument("--aurochs-root", type=Path, help="Aurochs checkout for PPTX rendering")
    parser.add_argument("--pdf-render-dpi", type=int, default=144)
    parser.add_argument("--render-cache-dir", type=Path)
    parser.add_argument("--ocr-cache-dir", type=Path)
    parser.add_argument("--semantic-cache-dir", type=Path)
    parser.add_argument("--semantic-timeout", type=float, default=DEFAULT_SEMANTIC_TIMEOUT, help="Gemini time budget in seconds")
    parser.add_argument("--fresh-semantic", action="store_true")
    parser.add_argument("--quiet", action="store_true", help="suppress per-submission progress messages")
    args = parser.parse_args(argv)
    if not args.sih and (args.sih_url or args.refresh_problems):
        parser.error("--sih-url and --refresh-problems require --sih")
    if args.fresh_semantic and not args.gemini:
        parser.error("--fresh-semantic requires --gemini")

    try:
        if args.gemini:
            load_dotenv()
        input_dirs = args.input_dir
        if input_dirs is None and not args.sources:
            input_dirs = [Path("submissions")]
        sources = discover_sources(args.sources, input_dirs or (), recursive=not args.no_recursive)

        problem = load_problem_statement(args.problem) if args.problem else None
        if args.problem_dir:
            problem_resolver = _problem_resolver(args.problem_dir)
        elif args.sih:
            problem_resolver = OfficialProblemScraper(
                args.sih_url or DEFAULT_SIH_PROBLEM_URL,
                cache_dir=args.problem_cache_dir,
                timeout=args.sih_timeout,
                refresh=args.refresh_problems,
            ).resolve
        else:
            problem_resolver = None
        results = rank_submissions(
            sources,
            args.output_dir,
            problem=problem,
            problem_resolver=problem_resolver,
            native_only=args.native_only,
            skip_render=args.skip_render,
            skip_ocr=args.skip_ocr,
            enable_semantic=args.gemini,
            skip_semantic=args.skip_semantic,
            aurochs_root=args.aurochs_root,
            pdf_render_dpi=args.pdf_render_dpi,
            render_cache_dir=args.render_cache_dir,
            ocr_cache_dir=args.ocr_cache_dir,
            semantic_cache_dir=args.semantic_cache_dir,
            semantic_timeout=args.semantic_timeout,
            fresh_semantic=args.fresh_semantic,
            progress=None if args.quiet else _progress,
        )
    except (OSError, ProblemStatementError, ValueError) as exc:
        parser.error(str(exc))
    scored = sum(result.final_score is not None for result in results)
    failed = sum(result.status == "failed" for result in results)
    print(f"Evaluated {len(results)} submissions sequentially; {scored} scored; {failed} failed; Markdown output: {args.output_dir}")
    return 1 if failed else 0


def _progress(index: int, total: int, source: Path) -> None:
    print(f"[{index}/{total}] Processing {source.name}", file=sys.stderr)


def _problem_resolver(problem_dir: Path):
    root = problem_dir.expanduser().resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"problem directory does not exist: {root}")
    problems: dict[str, Any] = {}
    for path in sorted(root.glob("*.json")):
        problem = load_problem_statement(path)
        for key in {normalize_ps_id(problem.id), normalize_ps_id(path.stem)}:
            existing = problems.get(key)
            if existing is not None and existing.to_dict() != problem.to_dict():
                raise ValueError(f"multiple problem statements map to PS ID {key}")
            problems[key] = problem
    if not problems:
        raise ValueError(f"no problem JSON files found in: {root}")

    def resolve(ps_id: str):
        problem = problems.get(normalize_ps_id(ps_id))
        if problem is None:
            raise ProblemStatementError(f"no problem statement found for PS ID {ps_id}")
        return problem

    return resolve


if __name__ == "__main__":
    sys.exit(main())
