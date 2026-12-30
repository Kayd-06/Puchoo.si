"""Handwritten notebook and daily register photo capture (vision OCR to table).

Accepts a photo (JPEG, PNG, or WEBP), sends it to a configured vision provider
behind a small interface, and returns a structured editable table with optional
per-cell low-confidence flags. Nothing is saved during extraction; only after
the user reviews and confirms the table is it converted to CSV and passed into
the normal workspace upload pipeline.
"""

from __future__ import annotations

import base64
import csv
from dataclasses import dataclass, field
import io
import json
import logging
import os
import re
from typing import Any, Protocol

import httpx

logger = logging.getLogger(__name__)

DEFAULT_MAX_PHOTO_BYTES = 10 * 1024 * 1024  # 10 MiB
HARD_MAX_PHOTO_BYTES = 20 * 1024 * 1024  # 20 MiB
DEFAULT_VISION_PROVIDER = "gemini"
DEFAULT_GEMINI_MODEL = "gemini-flash-latest"
DEFAULT_VISION_TIMEOUT_SECONDS = 45.0
MAX_REVIEW_COLUMNS = 100
MAX_REVIEW_ROWS = 5_000
MAX_CELL_LENGTH = 2_000

ALLOWED_IMAGE_MIMES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}

_CURRENCY_CELL_RE = re.compile(
    r"""
    ^\s*
    (?P<sign>[-+])?\s*
    (?P<prefix>(?:₹|rs\.?|inr)\s*)?
    (?P<sign2>[-+])?\s*
    (?P<digits>\d{1,3}(?:,\d{2,3})*|\d+)
    (?P<decimals>\.\d+)?
    \s*(?P<suffix>/-)?
    \s*$
    """,
    re.IGNORECASE | re.VERBOSE,
)

_EXTRACTION_PROMPT = """You are reading a photo of a handwritten notebook, ledger, or daily register from an Indian small business or school.
Extract the tabular data into strict JSON with this exact shape:
{
  "suggested_table_name": "short_snake_case_name",
  "columns": ["Column 1", "Column 2"],
  "rows": [["val1", "val2"]],
  "low_confidence": [{"row": 0, "col": 1, "reason": "Smudged digit"}],
  "notes": ["Optional short note if any lines were cut off or unclear"]
}

Rules:
1. Keep mixed Hindi (Devanagari or Hinglish) and English text exactly as written. Do not translate.
2. Keep Indian dates in dd/mm/yyyy format. Never swap day and month to US mm/dd/yyyy format.
3. Preserve Indian currency amounts accurately (for example ₹1,250, Rs. 500, 1,20,000).
4. Every row in "rows" must have the exact same length as "columns". Use "" for blank cells.
5. Add an entry to "low_confidence" (0-based row and col indices) for every cell that is smudged, crossed out, partially cut off, or hard to read.
6. Return ONLY valid JSON with no markdown fences and no extra text.
"""


class PhotoCaptureConfigError(RuntimeError):
    """Raised when no vision provider or API key is configured."""


class PhotoCaptureValidationError(ValueError):
    """Raised when an uploaded image or confirmed table fails validation."""

    def __init__(self, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class PhotoCaptureError(RuntimeError):
    """Raised when the vision provider fails or returns an unusable response."""


@dataclass(frozen=True)
class PhotoExtractionResult:
    suggested_table_name: str
    columns: list[str]
    rows: list[list[str]]
    low_confidence: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    provider: str = DEFAULT_VISION_PROVIDER
    model: str = DEFAULT_GEMINI_MODEL

    def as_dict(self) -> dict[str, Any]:
        return {
            "suggested_table_name": self.suggested_table_name,
            "columns": self.columns,
            "rows": self.rows,
            "low_confidence": self.low_confidence,
            "notes": self.notes,
            "provider": self.provider,
            "model": self.model,
        }


class VisionProvider(Protocol):
    """Minimal interface for vision-to-table extraction backends."""

    provider_name: str
    model_name: str

    def extract_table(
        self,
        image_bytes: bytes,
        mime_type: str,
        *,
        hint: str = "",
    ) -> PhotoExtractionResult: ...


def max_photo_bytes() -> int:
    raw = (os.getenv("PUCHOO_PHOTO_MAX_BYTES") or "").strip()
    if raw:
        try:
            parsed = int(raw)
            if 1024 <= parsed <= HARD_MAX_PHOTO_BYTES:
                return parsed
        except ValueError:
            pass
    return DEFAULT_MAX_PHOTO_BYTES


def sniff_image_mime(contents: bytes) -> str | None:
    """Detect JPEG, PNG, or WEBP strictly from file magic bytes."""

    if len(contents) < 12:
        return None
    if contents.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if contents.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if contents[:4] == b"RIFF" and contents[8:12] == b"WEBP":
        return "image/webp"
    return None


def validate_photo_upload(
    contents: bytes,
    *,
    filename: str = "",
    limit_bytes: int | None = None,
) -> str:
    """Validate image bytes and return the sniffed MIME type."""

    limit = limit_bytes if limit_bytes is not None else max_photo_bytes()
    if not contents:
        raise PhotoCaptureValidationError("Choose a photo to extract.")
    if len(contents) > limit:
        mb = max(1, round(limit / (1024 * 1024)))
        raise PhotoCaptureValidationError(
            f"Photo is too large. Upload a JPEG, PNG, or WEBP image under {mb} MB.",
            status_code=413,
        )
    mime = sniff_image_mime(contents)
    if mime not in ALLOWED_IMAGE_MIMES:
        raise PhotoCaptureValidationError(
            "Unsupported image format. Upload a JPEG, PNG, or WEBP photo."
        )
    if filename:
        lower = filename.lower()
        if "." in lower:
            ext = "." + lower.rsplit(".", 1)[1]
            if ext not in {".jpg", ".jpeg", ".png", ".webp"}:
                raise PhotoCaptureValidationError(
                    "Unsupported image format. Upload a JPEG, PNG, or WEBP photo."
                )
    return mime


def _sanitize_table_name(raw: object) -> str:
    text = str(raw or "").strip().lower()
    cleaned = re.sub(r"[^a-z0-9]+", "_", text).strip("_")
    return (cleaned[:50] or "notebook_register")


def _strip_json_fences(raw_text: str) -> str:
    text = raw_text.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 2 and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    return text


def parse_extraction_payload(
    raw_text: str,
    *,
    provider: str,
    model: str,
) -> PhotoExtractionResult:
    """Parse and normalize a vision model's JSON response."""

    cleaned_text = _strip_json_fences(raw_text)
    try:
        payload = json.loads(cleaned_text)
    except json.JSONDecodeError as exc:
        raise PhotoCaptureError(
            "Could not read a structured table from that photo. Try a clearer, well-lit shot."
        ) from exc

    if not isinstance(payload, dict):
        raise PhotoCaptureError("Vision model returned an unexpected response format.")

    raw_columns = payload.get("columns")
    if not isinstance(raw_columns, list) or not raw_columns:
        raise PhotoCaptureError(
            "No table columns were detected in this photo. Try cropping closer to the register."
        )

    columns: list[str] = []
    for idx, col in enumerate(raw_columns[:MAX_REVIEW_COLUMNS]):
        label = str(col if col is not None else "").strip()
        columns.append(label or f"Column {idx + 1}")

    raw_rows = payload.get("rows")
    if not isinstance(raw_rows, list):
        raw_rows = []

    col_count = len(columns)
    rows: list[list[str]] = []
    for raw_row in raw_rows[:MAX_REVIEW_ROWS]:
        if not isinstance(raw_row, list):
            continue
        cells = [
            str(cell if cell is not None else "").strip()[:MAX_CELL_LENGTH]
            for cell in raw_row[:col_count]
        ]
        if len(cells) < col_count:
            cells.extend([""] * (col_count - len(cells)))
        rows.append(cells)

    low_confidence: list[dict[str, Any]] = []
    seen_flags: set[tuple[int, int]] = set()
    raw_flags = payload.get("low_confidence")
    if isinstance(raw_flags, list):
        for item in raw_flags:
            if not isinstance(item, dict):
                continue
            r = item.get("row")
            c = item.get("col")
            if isinstance(r, bool) or isinstance(c, bool):
                continue
            if not isinstance(r, int) or not isinstance(c, int):
                continue
            if 0 <= r < len(rows) and 0 <= c < col_count and (r, c) not in seen_flags:
                seen_flags.add((r, c))
                reason = str(item.get("reason") or "Check this value").strip()[:200]
                low_confidence.append({"row": r, "col": c, "reason": reason})

    notes: list[str] = []
    raw_notes = payload.get("notes")
    if isinstance(raw_notes, list):
        for note in raw_notes[:10]:
            text = str(note or "").strip()[:300]
            if text:
                notes.append(text)

    return PhotoExtractionResult(
        suggested_table_name=_sanitize_table_name(payload.get("suggested_table_name")),
        columns=columns,
        rows=rows,
        low_confidence=low_confidence,
        notes=notes,
        provider=provider,
        model=model,
    )


class GeminiVisionProvider:
    """Google Gemini REST API vision provider using httpx (no extra SDK required)."""

    provider_name = "gemini"

    def __init__(
        self,
        api_key: str,
        *,
        model: str = DEFAULT_GEMINI_MODEL,
        timeout_seconds: float = DEFAULT_VISION_TIMEOUT_SECONDS,
        base_url: str = "https://generativelanguage.googleapis.com/v1beta",
    ) -> None:
        self._api_key = api_key.strip()
        if not self._api_key:
            raise PhotoCaptureConfigError("Photo capture is not configured.")
        self.model_name = model.strip() or DEFAULT_GEMINI_MODEL
        self._timeout = timeout_seconds
        self._base_url = base_url.rstrip("/")

    def extract_table(
        self,
        image_bytes: bytes,
        mime_type: str,
        *,
        hint: str = "",
    ) -> PhotoExtractionResult:
        prompt = _EXTRACTION_PROMPT
        clean_hint = hint.strip()[:200]
        if clean_hint:
            prompt = f"{prompt}\nUser context about this page: {clean_hint}"

        body = {
            "contents": [
                {
                    "parts": [
                        {"text": prompt},
                        {
                            "inline_data": {
                                "mime_type": mime_type,
                                "data": base64.b64encode(image_bytes).decode("ascii"),
                            }
                        },
                    ]
                }
            ],
            "generationConfig": {
                "temperature": 0.1,
                "responseMimeType": "application/json",
            },
        }
        url = f"{self._base_url}/models/{self.model_name}:generateContent"
        try:
            with httpx.Client(timeout=self._timeout) as client:
                response = client.post(
                    url,
                    headers={
                        "Content-Type": "application/json",
                        "x-goog-api-key": self._api_key,
                    },
                    json=body,
                )
        except httpx.TimeoutException as exc:
            logger.warning("photo capture vision request timed out provider=gemini")
            raise PhotoCaptureError(
                "Photo extraction timed out. Try again or use a smaller image."
            ) from exc
        except httpx.HTTPError as exc:
            logger.warning("photo capture vision request failed provider=gemini type=%s", type(exc).__name__)
            raise PhotoCaptureError(
                "Could not reach the photo extraction service. Try again shortly."
            ) from exc

        if response.status_code >= 400:
            logger.warning(
                "photo capture vision provider returned status=%s provider=gemini",
                response.status_code,
            )
            raise PhotoCaptureError(
                "The photo extraction service could not process this image right now."
            )

        try:
            data = response.json()
            candidates = data.get("candidates") or []
            parts = candidates[0]["content"]["parts"]
            text = "".join(str(part.get("text", "")) for part in parts if isinstance(part, dict))
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise PhotoCaptureError(
                "The photo extraction service returned an empty response."
            ) from exc

        if not text.strip():
            raise PhotoCaptureError(
                "No readable table was found in that photo. Try a clearer image."
            )

        return parse_extraction_payload(
            text,
            provider=self.provider_name,
            model=self.model_name,
        )


def get_vision_provider() -> VisionProvider:
    """Resolve the configured vision provider from environment variables."""

    provider_name = (os.getenv("PUCHOO_VISION_PROVIDER") or DEFAULT_VISION_PROVIDER).strip().lower()
    if provider_name == "gemini":
        api_key = (os.getenv("GEMINI_API_KEY") or "").strip()
        if not api_key:
            raise PhotoCaptureConfigError(
                "Photo capture is not configured. Set GEMINI_API_KEY on the server to enable it."
            )
        model = (os.getenv("PUCHOO_VISION_MODEL") or DEFAULT_GEMINI_MODEL).strip() or DEFAULT_GEMINI_MODEL
        timeout_raw = (os.getenv("PUCHOO_VISION_TIMEOUT_SECONDS") or "").strip()
        timeout = DEFAULT_VISION_TIMEOUT_SECONDS
        if timeout_raw:
            try:
                parsed = float(timeout_raw)
                if 5.0 <= parsed <= 180.0:
                    timeout = parsed
            except ValueError:
                pass
        return GeminiVisionProvider(api_key, model=model, timeout_seconds=timeout)

    raise PhotoCaptureConfigError(
        f"Photo capture is not configured for provider '{provider_name}'."
    )


def extract_table_from_photo(
    contents: bytes,
    *,
    filename: str = "",
    hint: str = "",
    provider: VisionProvider | None = None,
) -> PhotoExtractionResult:
    """Validate an uploaded image and extract a table without saving anything."""

    mime_type = validate_photo_upload(contents, filename=filename)
    active_provider = provider or get_vision_provider()
    return active_provider.extract_table(contents, mime_type, hint=hint)


def _parse_indian_currency_cell(value: str) -> tuple[str | None, bool]:
    """Return (clean_numeric_string, had_currency_or_comma_marker)."""

    match = _CURRENCY_CELL_RE.match(value)
    if not match:
        return None, False
    sign = match.group("sign") or match.group("sign2") or ""
    if match.group("sign") and match.group("sign2"):
        return None, False
    digits = match.group("digits")
    decimals = match.group("decimals") or ""
    has_marker = bool(match.group("prefix") or match.group("suffix") or "," in digits)
    clean_digits = digits.replace(",", "")
    if sign == "+":
        sign = ""
    return f"{sign}{clean_digits}{decimals}", has_marker


def normalize_indian_table(
    columns: list[str],
    rows: list[list[str]],
) -> tuple[list[str], list[list[str]]]:
    """Normalize reviewed table cells for SQLite ingestion while preserving Indian formats.

    - Mixed Hindi (Devanagari) and English text is kept as-is.
    - Dates like dd/mm/yyyy are kept as clean strings without US date flipping.
    - Columns where every non-empty cell is an Indian currency/number amount (and
      at least one cell uses ₹, Rs., INR, /-, or comma grouping) are cleaned to
      plain numeric strings so SQL aggregations (SUM, AVG) work directly.
    """

    clean_columns = [str(col).strip() for col in columns]
    col_count = len(clean_columns)
    clean_rows: list[list[str]] = []
    for row in rows:
        padded = [str(cell if cell is not None else "").strip() for cell in row[:col_count]]
        if len(padded) < col_count:
            padded.extend([""] * (col_count - len(padded)))
        if any(cell != "" for cell in padded):
            clean_rows.append(padded)

    for col_idx in range(col_count):
        non_empty = [row[col_idx] for row in clean_rows if row[col_idx] != ""]
        if not non_empty:
            continue
        parsed_values: list[str] = []
        any_marker = False
        all_match = True
        for val in non_empty:
            clean_num, had_marker = _parse_indian_currency_cell(val)
            if clean_num is None:
                all_match = False
                break
            parsed_values.append(clean_num)
            any_marker = any_marker or had_marker
        if all_match and any_marker:
            it = iter(parsed_values)
            for row in clean_rows:
                if row[col_idx] != "":
                    row[col_idx] = next(it)

    return clean_columns, clean_rows


def table_to_csv_bytes(columns: list[str], rows: list[list[str]]) -> bytes:
    """Validate and serialize a confirmed review table into UTF-8 CSV bytes."""

    if not columns:
        raise PhotoCaptureValidationError("Add at least one column before saving.")
    if len(columns) > MAX_REVIEW_COLUMNS:
        raise PhotoCaptureValidationError(
            f"Tables can have at most {MAX_REVIEW_COLUMNS} columns."
        )
    if len(rows) > MAX_REVIEW_ROWS:
        raise PhotoCaptureValidationError(
            f"Tables can have at most {MAX_REVIEW_ROWS:,} rows."
        )

    clean_columns, clean_rows = normalize_indian_table(columns, rows)
    if any(not col for col in clean_columns):
        raise PhotoCaptureValidationError("Every column needs a name before saving.")
    if not clean_rows:
        raise PhotoCaptureValidationError("Add at least one non-empty row before saving.")

    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(clean_columns)
    writer.writerows(clean_rows)
    return buf.getvalue().encode("utf-8")
