"""Unit tests for notebook and register photo capture (vision OCR to table)."""

from __future__ import annotations

import csv
import io
import json

import httpx
import pytest

from apps.core.photo_capture import (
    GeminiVisionProvider,
    PhotoCaptureConfigError,
    PhotoCaptureError,
    PhotoCaptureValidationError,
    extract_table_from_photo,
    get_vision_provider,
    normalize_indian_table,
    parse_extraction_payload,
    sniff_image_mime,
    table_to_csv_bytes,
    validate_photo_upload,
)

TINY_JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 20
TINY_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 20
TINY_WEBP = b"RIFF\x14\x00\x00\x00WEBP" + b"\x00" * 16


def test_sniff_and_validate_supported_image_formats():
    assert sniff_image_mime(TINY_JPEG) == "image/jpeg"
    assert sniff_image_mime(TINY_PNG) == "image/png"
    assert sniff_image_mime(TINY_WEBP) == "image/webp"

    assert validate_photo_upload(TINY_JPEG, filename="register.jpg") == "image/jpeg"
    assert validate_photo_upload(TINY_PNG, filename="page.PNG") == "image/png"
    assert validate_photo_upload(TINY_WEBP, filename="note.webp") == "image/webp"


@pytest.mark.parametrize(
    ("payload", "filename"),
    [
        (b"%PDF-1.7\nfake pdf content", "scan.pdf"),
        (b"PK\x03\x04fake zip archive", "archive.zip"),
        (b"month,sales\nJan,100\n", "sales.csv"),
        (TINY_PNG, "wrong_ext.pdf"),
    ],
)
def test_validate_photo_rejects_non_images(payload, filename):
    with pytest.raises(PhotoCaptureValidationError) as exc_info:
        validate_photo_upload(payload, filename=filename)
    assert exc_info.value.status_code == 400


def test_validate_photo_rejects_empty_and_oversized():
    with pytest.raises(PhotoCaptureValidationError) as empty_exc:
        validate_photo_upload(b"", filename="empty.jpg")
    assert empty_exc.value.status_code == 400

    with pytest.raises(PhotoCaptureValidationError) as big_exc:
        validate_photo_upload(TINY_JPEG + b"x" * 2048, filename="big.jpg", limit_bytes=1024)
    assert big_exc.value.status_code == 413


def test_parse_extraction_payload_normalizes_rows_and_low_confidence():
    raw = """```json
    {
      "suggested_table_name": "Daily Kirana Sales!",
      "columns": ["Date", "Item", "Amount"],
      "rows": [
        ["25/03/2026", "चाय / Chai", "₹250"],
        ["26/03/2026", "Atta 5kg"]
      ],
      "low_confidence": [
        {"row": 0, "col": 2, "reason": "Smudged zero"},
        {"row": 9, "col": 0, "reason": "Out of range should be dropped"}
      ],
      "notes": ["Bottom margin slightly cropped"]
    }
    ```"""

    result = parse_extraction_payload(raw, provider="gemini", model="gemini-2.5-flash")
    assert result.suggested_table_name == "daily_kirana_sales"
    assert result.columns == ["Date", "Item", "Amount"]
    assert result.rows == [
        ["25/03/2026", "चाय / Chai", "₹250"],
        ["26/03/2026", "Atta 5kg", ""],
    ]
    assert result.low_confidence == [{"row": 0, "col": 2, "reason": "Smudged zero"}]
    assert result.notes == ["Bottom margin slightly cropped"]


def test_parse_extraction_payload_rejects_invalid_json_or_empty_columns():
    with pytest.raises(PhotoCaptureError):
        parse_extraction_payload("not valid json", provider="gemini", model="gemini-2.5-flash")

    with pytest.raises(PhotoCaptureError):
        parse_extraction_payload('{"columns": [], "rows": []}', provider="gemini", model="gemini-2.5-flash")


def test_normalize_indian_table_cleans_currency_and_preserves_dates_and_hindi():
    cols, rows = normalize_indian_table(
        ["Date", "Party", "Amount", "Notes"],
        [
            ["25/03/2026", "रमेश किराना (Ramesh)", "₹1,250", "Cash / नकद"],
            ["04/04/2026", "Sharma Traders", "Rs. 1,20,000.50", "Paid"],
            ["15/04/2026", "गीता स्टोर", "INR 500/-", "Balance ₹50"],
        ],
    )
    assert cols == ["Date", "Party", "Amount", "Notes"]
    # Dates remain dd/mm/yyyy; mixed Hindi/English text untouched; Amount column cleaned for SQL math.
    assert rows[0] == ["25/03/2026", "रमेश किराना (Ramesh)", "1250", "Cash / नकद"]
    assert rows[1] == ["04/04/2026", "Sharma Traders", "120000.50", "Paid"]
    assert rows[2] == ["15/04/2026", "गीता स्टोर", "500", "Balance ₹50"]


def test_table_to_csv_bytes_roundtrips_utf8():
    csv_bytes = table_to_csv_bytes(
        ["Date", "Item", "Amount"],
        [["12/03/2026", "दूध / Milk", "₹1,200"]],
    )
    parsed = list(csv.reader(io.StringIO(csv_bytes.decode("utf-8"))))
    assert parsed == [
        ["Date", "Item", "Amount"],
        ["12/03/2026", "दूध / Milk", "1200"],
    ]


def test_get_vision_provider_requires_key(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("PUCHOO_VISION_PROVIDER", raising=False)
    with pytest.raises(PhotoCaptureConfigError, match="not configured"):
        get_vision_provider()

    monkeypatch.setenv("PUCHOO_VISION_PROVIDER", "unknown_provider")
    with pytest.raises(PhotoCaptureConfigError, match="not configured"):
        get_vision_provider()


def test_gemini_provider_sends_key_in_header_and_parses_response(monkeypatch):
    captured = {}

    def fake_post(self, url, *, headers=None, json=None):
        captured["url"] = url
        captured["headers"] = headers
        captured["json"] = json
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": '{"suggested_table_name": "fees", "columns": ["Student", "Fee"], "rows": [["Aarav", "₹1,500"]], "low_confidence": []}'
                                }
                            ]
                        }
                    }
                ]
            },
        )

    monkeypatch.setattr(httpx.Client, "post", fake_post)
    provider = GeminiVisionProvider("fake-test-key", model="gemini-2.5-flash")
    result = extract_table_from_photo(TINY_PNG, filename="fees.png", hint="School fees", provider=provider)

    assert "fake-test-key" not in captured["url"]
    assert captured["headers"]["x-goog-api-key"] == "fake-test-key"
    assert result.columns == ["Student", "Fee"]
    assert result.rows == [["Aarav", "₹1,500"]]
    assert result.suggested_table_name == "fees"


def test_gemini_provider_handles_http_error(monkeypatch):
    def fake_post(self, url, *, headers=None, json=None):
        return httpx.Response(500, json={"error": {"message": "upstream failure"}})

    monkeypatch.setattr(httpx.Client, "post", fake_post)
    provider = GeminiVisionProvider("fake-test-key")
    with pytest.raises(PhotoCaptureError):
        provider.extract_table(TINY_JPEG, "image/jpeg")
