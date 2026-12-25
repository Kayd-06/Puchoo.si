"""Query and translation routes accept the extra Sarvam text languages."""

import pytest

from apps.api.routers import query as query_router
from apps.api.routers import sarvam

NEW_TEXT_CODES = [
    "od-IN", "ur-IN", "as-IN", "ne-IN", "sa-IN", "kok-IN", "mai-IN",
    "doi-IN", "brx-IN", "mni-IN", "sat-IN", "ks-IN", "sd-IN",
]


class FakeSarvam:
    calls: list[tuple] = []

    def translate(self, text, target_language, *, source_language="en-IN"):
        FakeSarvam.calls.append((text, target_language, source_language))
        return f"[{target_language}] {text}"


@pytest.fixture
def fake_sarvam(monkeypatch):
    FakeSarvam.calls = []
    monkeypatch.setattr(query_router, "SarvamClient", FakeSarvam)
    monkeypatch.setattr(query_router, "_translation_cache", {})
    return FakeSarvam


@pytest.mark.parametrize("code", NEW_TEXT_CODES)
def test_text_only_languages_are_used_for_translation(code, fake_sarvam):
    language = query_router._spoken_language(code)
    assert language == code
    assert query_router._translate_for_sql("question", language) == "[en-IN] question"
    assert query_router._translate_for_display("Total is 200.", language) == f"[{code}] Total is 200."
    assert fake_sarvam.calls[0] == ("question", "en-IN", code)


def test_odia_iso_code_maps_to_sarvam_odia():
    assert query_router.to_sarvam_language("or-IN") == "od-IN"
    assert query_router.to_sarvam_language("or") == "od-IN"


@pytest.mark.parametrize("code", ["fr-FR", "de-DE", "xx-IN", "auto"])
def test_unsupported_languages_skip_translation(code):
    assert query_router.to_sarvam_language(code) is None


@pytest.mark.parametrize(
    ("question", "language"),
    [
        ("ମୋଟ ବିକ୍ରୟ କେତେ?", "od-IN"),
        ("کل فروخت کتنی ہے؟", "ur-IN"),
        ("মুঠ বিক্ৰী কিমান?", "as-IN"),
        ("ᱢᱩᱴ ᱟᱹᱠᱷᱨᱤᱧ ᱛᱤᱱᱟᱹᱜ?", "sat-IN"),
        ("ꯑꯄꯨꯟꯕ ꯌꯣꯟꯈꯤꯕ ꯀꯌꯥꯅꯣ?", "mni-IN"),
        ("মোট বিক্রয় কত?", "bn-IN"),
    ],
)
def test_typed_questions_detect_text_only_scripts(question, language):
    assert query_router._infer_indic_language(question) == language


@pytest.mark.parametrize("code", NEW_TEXT_CODES)
def test_translate_request_accepts_new_languages(code):
    request = sarvam.TranslationRequest(text="Total sales", target_language=code)
    assert request.target_language == code


def test_translate_request_normalizes_odia_alias_and_rejects_unknown_languages():
    assert sarvam.TranslationRequest(text="x", target_language="or-IN").target_language == "od-IN"
    with pytest.raises(ValueError):
        sarvam.TranslationRequest(text="x", target_language="fr-FR")


def test_languages_route_lists_capabilities():
    payload = sarvam.languages(user={})
    by_code = {item["code"]: item for item in payload["languages"]}
    assert len(by_code) == 23
    assert by_code["hi-IN"]["voice"] is True
    assert by_code["ur-IN"]["voice"] is False
    assert by_code["ur-IN"]["translation"] is True
