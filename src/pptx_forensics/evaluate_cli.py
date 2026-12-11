"""Command-line interface for deck evaluation."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from .deck_evaluation import (
    DEFAULT_SEMANTIC_TIMEOUT,
    ProblemStatementError,
    evaluate_deck_file,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Evaluate a canonical DeckIR presentation")
    parser.add_argument("--deck-ir", required=True, type=Path, help="canonical DeckIR JSON input")
    parser.add_argument("--problem", type=Path, help="weighted problem statement JSON input")
    parser.add_argument("--render-dir", type=Path, help="directory containing rendered slide images")
    parser.add_argument("--deck-only", action="store_true", help="skip problem alignment and semantic proposal scoring")
    parser.add_argument("--semantic-cache-dir", type=Path, help="cache directory for validated Gemini responses")
    cloud = parser.add_mutually_exclusive_group()
    cloud.add_argument("--gemini", action="store_true", help="allow Gemini to receive extracted text and selected render images")
    cloud.add_argument("--skip-semantic", action="store_true", help="explicitly disable Gemini (the default)")
    parser.add_argument(
        "--fresh-semantic",
        action="store_true",
        help="bypass the semantic cache and request a fresh model score",
    )
    parser.add_argument("--semantic-timeout", type=float, default=DEFAULT_SEMANTIC_TIMEOUT, help="Gemini time budget in seconds")
    parser.add_argument("--output", type=Path, help="write evaluation JSON to this path instead of stdout")
    args = parser.parse_args(argv)
    if args.problem is None and not args.deck_only:
        parser.error("--problem is required unless --deck-only is used")
    if args.gemini and args.deck_only:
        parser.error("--gemini cannot be used with --deck-only")
    if args.fresh_semantic and not args.gemini:
        parser.error("--fresh-semantic requires --gemini")
    try:
        result = evaluate_deck_file(
            args.deck_ir,
            args.problem,
            deck_only=args.deck_only,
            render_dir=args.render_dir,
            semantic_cache_dir=args.semantic_cache_dir,
            semantic_timeout=args.semantic_timeout,
            enable_semantic=args.gemini,
            skip_semantic=args.skip_semantic,
            fresh_semantic=args.fresh_semantic,
        )
    except (OSError, ProblemStatementError, ValueError) as exc:
        parser.error(str(exc))
    output = json.dumps(result, indent=2, sort_keys=True) + "\n"
    if args.output is None:
        print(output, end="")
    else:
        destination = args.output.expanduser().resolve()
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(output, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
