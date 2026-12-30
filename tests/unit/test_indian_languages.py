"""Supported Indian languages, code normalization, and provider capabilities."""

import pytest

from apps.core.gnani_client import (
    SUPPORTED_LANGUAGE_CODES,
    GnaniClient,
    GnaniConfigurationError,
    speech_language_or_fallback,
)
from apps.core.indian_languages import (
    GNANI_VOICE_LANGUAGE_CODES,
    INDIAN_LANGUAGES,
    SARVAM_TRANSLATION_LANGUAGE_CODES,
    TEXT_ONLY_LANGUAGE_CODES,
    is_translation_language,
    language_capabilities,
    normalize_language_code,
    supports_voice,
)
from apps.core.sarvam_client import SarvamClient

VOICE_CODES = {"bn-IN", "en-IN", "gu-IN", "hi-IN", "kn-IN", "ml-IN", "mr-IN", "pa-IN", "ta-IN", "te-IN"}
NEW_TEXT_CODES = {
    "od-IN", "ur-IN", "as-IN", "ne-IN", "sa-IN", "kok-IN", "mai-IN",
    "doi-IN", "brx-IN", "mni-IN", "sat-IN", "ks-IN", "sd-IN",
}


def test_catalog_covers_english_and_all_22_scheduled_languages():
    assert len(INDIAN_LANGUAGES) == 23
    assert len({language.code for language in INDIAN_LANGUAGES}) == 23
    assert SARVAM_TRANSLATION_LANGUAGE_CODES == VOICE_CODES | NEW_TEXT_CODES


def test_sarvam_sdk_accepts_every_catalog_language():
    typing = pytest.importorskip("typing")
    target = pytest.importorskip("sarvamai.types.translate_target_language")
    literal = typing.get_args(target.TranslateTargetLanguage)[0]
    assert SARVAM_TRANSLATION_LANGUAGE_CODES <= set(typing.get_args(literal))


def test_voice_languages_match_gnani_and_text_only_languages_do_not():
    assert GNANI_VOICE_LANGUAGE_CODES == VOICE_CODES
    assert SUPPORTED_LANGUAGE_CODES == VOICE_CODES
    assert TEXT_ONLY_LANGUAGE_CODES == NEW_TEXT_CODES
    for code in NEW_TEXT_CODES:
        assert is_translation_language(code)
        assert not supports_voice(code)


def test_capability_list_flags_text_and_voice_per_language():
    capabilities = {item["code"]: item for item in language_capabilities()}
    assert capabilities["ta-IN"] == {
        "code": "ta-IN",
        "english_name": "Tamil",
        "native_name": "தமிழ்",
        "translation": True,
        "voice": True,
    }
    assert capabilities["od-IN"]["voice"] is False
    assert capabilities["od-IN"]["translation"] is True
    assert capabilities["od-IN"]["native_name"] == "ଓଡ଼ିଆ"


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("or-IN", "od-IN"),
        ("or", "od-IN"),
        ("OD-in", "od-IN"),
        ("ur_IN", "ur-IN"),
        (" kok-IN ", "kok-IN"),
        ("as", "as-IN"),
        ("hi-en", "hi-IN"),
        ("sat-IN-x", None),
        ("", None),
        (None, None),
    ],
)
def test_language_codes_are_normalized(code, expected):
    assert normalize_language_code(code) == expected


class RecordingTranslate:
    def __init__(self):
        self.calls = []

    def translate(self, **kwargs):
        self.calls.append(kwargs)
        return {"translated_text": "translated"}


class FakeSdk:
    def __init__(self):
        self.text = RecordingTranslate()


@pytest.mark.parametrize("code", sorted(NEW_TEXT_CODES))
def test_sarvam_client_translates_new_text_languages(code):
    sdk = FakeSdk()
    client = SarvamClient(client=sdk)
    assert client.translate("Total sales", code) == "translated"
    assert sdk.text.calls[0]["target_language_code"] == code
    assert client.translate("ମୋଟ", "en-IN", source_language=code) == "translated"
    assert sdk.text.calls[1]["source_language_code"] == code


def test_sarvam_client_normalizes_odia_iso_alias():
    sdk = FakeSdk()
    SarvamClient(client=sdk).translate("Total sales", "or-IN")
    assert sdk.text.calls[0]["target_language_code"] == "od-IN"


@pytest.mark.parametrize("code", ["fr-FR", "xx-IN", "auto", "klingon"])
def test_sarvam_client_rejects_unsupported_translation_languages(code):
    sdk = FakeSdk()
    with pytest.raises(ValueError):
        SarvamClient(client=sdk).translate("Total sales", code)
    assert sdk.text.calls == []


@pytest.mark.parametrize("code", sorted(NEW_TEXT_CODES))
def test_gnani_speech_falls_back_to_english_for_text_only_languages(code):
    assert speech_language_or_fallback(code) == "en-IN"


def test_gnani_speech_keeps_supported_voice_languages():
    assert speech_language_or_fallback("ta-IN") == "ta-IN"
    assert speech_language_or_fallback("HI_in") == "hi-IN"
    assert speech_language_or_fallback(None) == "en-IN"


@pytest.mark.parametrize("code", ["od-IN", "ur-IN", "as-IN"])
def test_gnani_client_never_sends_text_only_languages_to_voice(code):
    client = GnaniClient.__new__(GnaniClient)
    with pytest.raises(GnaniConfigurationError):
        client.synthesize("Total sales", language_code=code)
    with pytest.raises(GnaniConfigurationError):
        client.transcribe(b"RIFF", "question.wav", language_code=code)
