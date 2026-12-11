# Changelog

## 0.2.0

- Batch review defaults to local deck-quality scoring. `--gemini` explicitly
  opts into proposal scoring and permits sending extracted text and selected
  slide images to Google. Without it, the final score remains `REVIEW`.
- `review-submissions` now requires `--problem`, `--problem-dir`, or `--sih`.
  Conflicting inferred problem IDs are sent to review rather than guessed.
- Removed manual score adjustments, forced problem IDs, custom bucket
  thresholds, and missing-evidence point overrides. Exact ties share a rank,
  and Gemini alignment results must address the configured requirement IDs.
- Scorecards show slide citations, missing evidence, and processing warnings.
  Same-named submissions keep distinct reports, and temporary paths no
  longer change evaluation fingerprints.
- Packaged the PPTX renderer bridge and added optional rasterization, batched
  PDF rendering, scanned-page OCR, and resource budgets. Reduced repeated
  evidence scans, OCR, diagram analysis, and temporary bundle writes.
- Batch review continues after individual file failures and exits with status
  `1` if any file failed. An unscored `REVIEW` is not a file failure.

The deck evaluation JSON schema is now `deck-evaluation-3.0`.
