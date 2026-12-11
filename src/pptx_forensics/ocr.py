"""Asset-scoped OCR with native-text gating and reproducible caching."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from functools import lru_cache
from io import BytesIO
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
from time import monotonic
from typing import Any, Protocol, Sequence

from .cache import atomic_write
from .limits import MAX_IMAGE_PIXELS, MAX_RENDER_BYTES
from .models import ExtractionReport

OCR_SCHEMA_VERSION = "ocr-v2"
MAX_OCR_TARGETS = 64
OCR_STAGE_SECONDS = 45


def _evidence_status(status: str) -> str:
    return {
        "ok": "verified",
        "ocr_unavailable": "not_applicable",
        "ocr_failed": "failed",
    }.get(status, "failed")


def _failure_class(status: str) -> str | None:
    return "ocr_failure" if status != "ok" else None


def _merge_stage_status(previous: str, current: str) -> str:
    if previous == "not_requested":
        return current
    if previous == current:
        return current
    if "failed" in {previous, current} and "verified" in {previous, current}:
        return "partial"
    if "not_applicable" in {previous, current}:
        return current if previous == "not_applicable" else previous
    return "partial"

class OcrAdapter(Protocol):
    """Engine contract used by the asset-scoped OCR pipeline."""

    name: str
    version: str

    def recognize(self, image: bytes, content_type: str) -> "OcrResult":
        ...


@dataclass(frozen=True)
class OcrResult:
    status: str
    text: str
    words: list[dict[str, Any]]
    lines: list[dict[str, Any]]
    image_width: int | None
    image_height: int | None
    confidence: float | None
    error: str | None = None
    failure_class: str | None = None


def _finite_payload(value: Any) -> bool:
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, dict):
        return all(_finite_payload(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return all(_finite_payload(item) for item in value)
    return True


def _checked_result(result: Any) -> OcrResult:
    if not isinstance(result, OcrResult):
        raise TypeError("OCR adapter returned an invalid result")
    if result.status not in {"ok", "ocr_unavailable", "ocr_failed"}:
        raise ValueError("OCR adapter returned an invalid status")
    if not isinstance(result.words, list) or not isinstance(result.lines, list):
        raise ValueError("OCR adapter returned invalid collections")
    if result.confidence is not None and (
        isinstance(result.confidence, bool)
        or not isinstance(result.confidence, (int, float))
        or not math.isfinite(float(result.confidence))
        or not 0 <= result.confidence <= 1
    ):
        raise ValueError("OCR adapter returned an invalid confidence")
    if not _finite_payload(asdict(result)):
        raise ValueError("OCR adapter returned non-finite values")
    return result


def _normalised_box(left: float, top: float, width: float, height: float, image_width: int, image_height: int) -> list[float]:
    return [
        round(left / image_width, 12),
        round(top / image_height, 12),
        round(width / image_width, 12),
        round(height / image_height, 12),
    ]


def _image_size(image: bytes) -> tuple[int, int]:
    try:
        from PIL import Image

        with Image.open(BytesIO(image)) as opened:
            if opened.width * opened.height > MAX_IMAGE_PIXELS:
                raise ValueError("image exceeds the OCR pixel budget")
            return opened.size
    except ImportError as exc:
        raise RuntimeError("Pillow is not installed") from exc
    except Exception as exc:
        raise RuntimeError(f"image decode failed: {exc}") from exc


@lru_cache(maxsize=8)
def _tesseract_version(executable: str, modified_ns: int) -> str:
    try:
        result = subprocess.run([executable, "--version"], capture_output=True, text=True, check=True, timeout=5.0)
        return result.stdout.splitlines()[0].strip() if result.stdout else "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


class TesseractOcrAdapter:
    """Tesseract TSV adapter returning word and line geometry."""

    name = "tesseract"

    def __init__(
        self,
        language: str = "eng",
        psm: int = 6,
        executable: str | None = None,
        timeout: float = 15.0,
    ) -> None:
        self.language = language
        self.psm = psm
        self.executable = executable or shutil.which("tesseract")
        self.timeout = timeout
        self.version = self._version()

    def _version(self) -> str:
        if not self.executable:
            return "unavailable"
        try:
            return _tesseract_version(self.executable, Path(self.executable).stat().st_mtime_ns)
        except OSError:
            return "unknown"

    def recognize(self, image: bytes, content_type: str) -> OcrResult:
        try:
            width, height = _image_size(image)
        except RuntimeError as exc:
            return OcrResult("ocr_unavailable", "", [], [], None, None, None, str(exc))
        if not self.executable:
            return OcrResult("ocr_unavailable", "", [], [], width, height, None, "tesseract is not installed")

        env = dict(os.environ, OMP_THREAD_LIMIT="1")
        try:
            result = subprocess.run(
                [self.executable, "stdin", "stdout", "--psm", str(self.psm), "-l", self.language, "tsv"],
                input=image, capture_output=True, timeout=self.timeout, env=env, check=False,
            )
        except subprocess.TimeoutExpired:
            return OcrResult("ocr_failed", "", [], [], width, height, None, f"tesseract timed out after {self.timeout}s")
        except OSError as exc:
            return OcrResult("ocr_failed", "", [], [], width, height, None, str(exc))
        if result.returncode != 0:
            return OcrResult("ocr_failed", "", [], [], width, height, None, result.stderr.decode("utf-8", "replace").strip() or "tesseract failed")

        words: list[dict[str, Any]] = []
        line_words: dict[tuple[str, str, str, str], list[dict[str, Any]]] = {}
        rows = result.stdout.decode("utf-8", "replace").splitlines()
        for row in rows[1:]:
            columns = row.split("\t")
            if len(columns) < 12 or columns[0] != "5":
                continue
            text = columns[11].strip()
            if not text:
                continue
            try:
                left, top, box_width, box_height = (float(columns[index]) for index in (6, 7, 8, 9))
                confidence = float(columns[10]) / 100.0
            except (TypeError, ValueError):
                continue
            if (
                not all(math.isfinite(value) for value in (left, top, box_width, box_height, confidence))
                or box_width < 0
                or box_height < 0
                or width <= 0
                or height <= 0
            ):
                continue
            word = {
                "text": text,
                "bbox": _normalised_box(left, top, box_width, box_height, width, height),
                "confidence": round(max(0.0, min(1.0, confidence)), 6),
            }
            words.append(word)
            key = (columns[2], columns[3], columns[4])
            line_words.setdefault(key, []).append(word)

        lines: list[dict[str, Any]] = []
        for line_items in line_words.values():
            boxes = [item["bbox"] for item in line_items]
            left = min(item[0] for item in boxes)
            top = min(item[1] for item in boxes)
            right = max(item[0] + item[2] for item in boxes)
            bottom = max(item[1] + item[3] for item in boxes)
            lines.append(
                {
                    "text": " ".join(item["text"] for item in line_items),
                    "bbox": [round(left, 12), round(top, 12), round(right - left, 12), round(bottom - top, 12)],
                    "confidence": round(sum(item["confidence"] for item in line_items) / len(line_items), 6),
                }
            )
        confidence = round(sum(item["confidence"] for item in words) / len(words), 6) if words else None
        return OcrResult(
            "ok",
            "\n".join(item["text"] for item in lines),
            words,
            lines,
            width,
            height,
            confidence,
        )


def _cache_root(cache_dir: str | Path | None) -> Path:
    if cache_dir is not None:
        return Path(cache_dir).expanduser().resolve()
    return Path(os.environ.get("XDG_CACHE_HOME", "~/.cache")).expanduser() / "pptx-forensics" / "ocr"


def _cache_key(asset_hash: str, adapter: OcrAdapter) -> str:
    language = getattr(adapter, "language", "")
    psm = getattr(adapter, "psm", "")
    return f"{asset_hash}+{adapter.name}+{adapter.version}+{language}+{psm}+{OCR_SCHEMA_VERSION}"


def _cache_path(cache_root: Path, key: str) -> Path:
    return cache_root / f"{hashlib.sha256(key.encode('utf-8')).hexdigest()}.json"


def _asset_candidates(report: ExtractionReport, slides: Sequence[int] | None) -> list[dict[str, Any]]:
    if report.canonical is None:
        return []
    allowed_slides = {f"slide-{number:02d}" for number in slides} if slides else None
    image_objects = [item for item in report.canonical.objects if item.get("type") == "image"]
    by_asset: dict[str, list[dict[str, Any]]] = {}
    for item in image_objects:
        if allowed_slides is None or item.get("slide_id") in allowed_slides:
            asset_id = item.get("asset_id")
            if asset_id:
                by_asset.setdefault(asset_id, []).append(item)
    candidates = []
    for asset in report.canonical.assets:
        if asset.get("type") != "media" or asset.get("id") not in by_asset:
            continue
        if any(item.get("text") for item in by_asset[asset["id"]]):
            continue  # Native text is authoritative; never OCR over it.
        candidates.append({"asset": asset, "objects": by_asset[asset["id"]]})
    return candidates


def _recognize_cached(
    report: ExtractionReport, engine: OcrAdapter, image: bytes, content_type: str, digest: str, root: Path,
) -> tuple[OcrResult, bool, str]:
    key = _cache_key(digest, engine)
    cached = _cache_path(root, key)
    try:
        return _checked_result(OcrResult(**json.loads(cached.read_text(encoding="utf-8")))), True, key
    except (OSError, TypeError, ValueError, UnicodeError, RecursionError):
        pass
    try:
        result = _checked_result(engine.recognize(image, content_type))
    except Exception as exc:
        return OcrResult("ocr_failed", "", [], [], None, None, None, str(exc)), False, key
    if result.status == "ok":
        try:
            atomic_write(cached, json.dumps(asdict(result), separators=(",", ":"), allow_nan=False).encode("utf-8"))
        except (OSError, TypeError, ValueError) as exc:
            report.warnings.append(f"OCR cache write failed: {exc}")
    return result, False, key


def run_ocr(
    report: ExtractionReport,
    source: str | Path,
    *,
    slides: Sequence[int] | None = None,
    asset_ids: Sequence[str] | None = None,
    adapter: OcrAdapter | None = None,
    cache_dir: str | Path | None = None,
    min_dimension: int = 256,
    skip: bool = False,
    reuse_existing: bool = False,
) -> list[dict[str, Any]]:
    """OCR displayed image assets only; never rasterize or OCR a full slide."""
    if skip or report.canonical is None:
        return []
    if slides is not None:
        available = {
            item.get("number")
            for item in report.canonical.slides
            if isinstance(item.get("number"), int) and not isinstance(item.get("number"), bool)
        }
        valid_slides = []
        for number in slides:
            if isinstance(number, bool) or not isinstance(number, int) or number not in available:
                report.warnings.append(f"OCR skipped unknown slide selection: {number!r}")
                continue
            valid_slides.append(number)
        slides = sorted(set(valid_slides))
        if not slides:
            return []
    ocr_adapter = adapter or TesseractOcrAdapter()
    wanted = set(asset_ids or [])
    candidates = _asset_candidates(report, slides)
    cache_root = _cache_root(cache_dir)
    try:
        cache_root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        report.warnings.append(f"OCR cache is unavailable: {exc}")
    evidence: list[dict[str, Any]] = []
    deadline = monotonic() + OCR_STAGE_SECONDS
    existing = {item["id"]: pos for pos, item in enumerate(report.canonical.ocr_evidence)}
    slides_by_id = {item["id"]: item for item in report.canonical.slides}
    noise = {
        item.get("object_id") for item in report.canonical.rendered_evidence
        if item.get("value", {}).get("type") == "image_role_candidate"
        and item.get("value", {}).get("image_role") in {"logo", "decorative_image", "decorative", "template"}
    }
    for candidate in candidates:
        asset = candidate["asset"]
        objects = candidate["objects"] if wanted else [obj for obj in candidate["objects"] if obj["id"] not in noise]
        if not objects or (wanted and asset["id"] not in wanted):
            continue
        record_id = f"ocr-{asset['id']}"
        if reuse_existing and record_id in existing:
            continue
        if len(evidence) >= MAX_OCR_TARGETS or monotonic() >= deadline:
            report.warnings.append("asset OCR budget reached; additional images were not assessed")
            break
        image, content_type = report.analysis_image(asset)
        digest = asset.get("sha256")
        if image and asset["id"] in report.analysis_images_by_id:
            digest = hashlib.sha256(image).hexdigest()
        if not image:
            result = OcrResult("ocr_failed", "", [], [], None, None, None, "image data is unavailable")
            cache_hit = False
            key = _cache_key(str(digest), ocr_adapter)
        else:
            if not wanted and min_dimension > 0:
                try:
                    width, height = _image_size(image)
                except RuntimeError:
                    width = height = 0
                if max(width, height) < min_dimension:
                    continue
            result, cache_hit, key = _recognize_cached(report, ocr_adapter, image, content_type, str(digest), cache_root)
        first_object = objects[0]
        evidence_status = _evidence_status(result.status)
        record = {
            "id": record_id,
            "slide_id": first_object["slide_id"],
            "object_id": first_object["id"],
            "bbox": [0.0, 0.0, 1.0, 1.0],
            "value": {
                "status": evidence_status,
                "engine_status": result.status,
                "asset_id": asset["id"],
                "asset_sha256": asset["sha256"],
                "analysis_image_sha256": digest,
                "coordinate_space": "asset_normalized",
                "text": result.text,
                "words": result.words,
                "lines": result.lines,
                "image_size": [result.image_width, result.image_height],
                "error": result.error,
                "failure_class": result.failure_class or _failure_class(result.status),
                "cache_key": key,
                "native_text_used": False,
            },
            "status": evidence_status,
            "confidence": result.confidence,
            "evidence_refs": [
                {"id": first_object["id"], "kind": "native_object"},
                {"id": asset["id"], "kind": "native_asset"},
            ],
            "source": {
                "layer": "ocr",
                "engine": ocr_adapter.name,
                "engine_version": ocr_adapter.version,
                "adapter": ocr_adapter.__class__.__name__,
                "cache_hit": cache_hit,
                "status": evidence_status,
            },
        }
        existing_index = existing.get(record_id)
        if existing_index is None:
            report.canonical.add_evidence("ocr_evidence", record)
        else:
            report.canonical.ocr_evidence[existing_index] = record
        for slide_id in {item["slide_id"] for item in objects}:
            slide_record = slides_by_id.get(slide_id)
            if slide_record is not None:
                visibility = slide_record.setdefault("visual_evidence_visibility", {})
                visibility["ocr"] = _merge_stage_status(visibility.get("ocr", "not_requested"), evidence_status)
        evidence.append(record)
    return evidence


def run_page_ocr(
    report: ExtractionReport,
    rendered_dir: str | Path,
    *,
    slides: Sequence[int] | None = None,
    cache_dir: str | Path | None = None,
    adapter: OcrAdapter | None = None,
) -> list[dict[str, Any]]:
    """OCR rendered PDF pages that have no native text. Preserve native fields."""
    deck = report.canonical
    if deck is None or report.convenience.get("adapter") != "pdf":
        return []
    root = _cache_root(cache_dir)
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        report.warnings.append(f"OCR cache is unavailable: {exc}")
    engine = adapter or TesseractOcrAdapter()
    output = []
    deadline = monotonic() + OCR_STAGE_SECONDS
    known = {record["id"] for record in deck.ocr_evidence}
    wanted = set(slides) if slides is not None else None
    verified = {
        record["slide_id"] for record in deck.rendered_evidence
        if record.get("status") == "verified" and record.get("value", {}).get("type") == "rendered_slide"
    }
    for slide in deck.slides:
        if wanted is not None and slide["number"] not in wanted:
            continue
        slide_id = slide["id"]
        record_id = f"ocr-page-{slide_id}"
        if slide_id not in verified or record_id in known or any(str(text).strip() for text in slide.get("text", [])):
            continue
        if len(output) >= MAX_OCR_TARGETS or monotonic() >= deadline:
            report.warnings.append("page OCR budget reached; additional pages were not assessed")
            break
        path = Path(rendered_dir) / f"slide-{slide['number']:02d}.png"
        try:
            with path.open("rb") as stream:
                data = stream.read(MAX_RENDER_BYTES + 1)
        except OSError as exc:
            report.warnings.append(f"Page {slide['number']} OCR input could not be read: {exc}")
            continue
        if len(data) > MAX_RENDER_BYTES:
            continue
        digest = hashlib.sha256(data).hexdigest()
        result, cache_hit, key = _recognize_cached(report, engine, data, "image/png", digest, root)
        status = _evidence_status(result.status)
        record = {
            "id": record_id, "slide_id": slide_id, "object_id": None, "bbox": [0.0, 0.0, 1.0, 1.0],
            "value": {
                "type": "rendered_page_ocr", "status": status, "coordinate_space": "slide_normalized",
                "analysis_image_sha256": digest, "text": result.text, "words": result.words, "lines": result.lines,
                "image_size": [result.image_width, result.image_height], "error": result.error, "cache_key": key,
            },
            "status": status, "confidence": result.confidence,
            "evidence_refs": [{"id": f"rendered-slide-{slide['number']:02d}", "kind": "rendered_slide"}],
            "source": {"layer": "ocr", "engine": engine.name, "engine_version": engine.version, "cache_hit": cache_hit},
        }
        deck.add_evidence("ocr_evidence", record)
        visibility = slide.setdefault("visual_evidence_visibility", {})
        visibility["ocr"] = _merge_stage_status(visibility.get("ocr", "not_requested"), status)
        output.append(record)
    return output
