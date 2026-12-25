"""Indian languages Puchoo.si can answer in, and what each provider supports.

Sarvam Translate (``sarvam-translate:v1``) translates between English and all 22
scheduled Indian languages. Gnani speech-to-text (Prisma) and text-to-speech
(Timbre) support English and nine of those languages. Languages that Sarvam can
translate but Gnani cannot speak are text-only: typed questions and answers
still work in them, but recorded speech and read-aloud audio are not available.

Provider lists were checked against the Sarvam and Gnani documentation and the
installed ``sarvamai`` SDK language enums.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class IndianLanguage:
    code: str
    english_name: str
    native_name: str
    voice: bool


# Order matches the language list shown in the app: voice languages first.
INDIAN_LANGUAGES: tuple[IndianLanguage, ...] = (
    IndianLanguage("en-IN", "English", "English", True),
    IndianLanguage("hi-IN", "Hindi", "हिन्दी", True),
    IndianLanguage("bn-IN", "Bengali", "বাংলা", True),
    IndianLanguage("gu-IN", "Gujarati", "ગુજરાતી", True),
    IndianLanguage("kn-IN", "Kannada", "ಕನ್ನಡ", True),
    IndianLanguage("ml-IN", "Malayalam", "മലയാളം", True),
    IndianLanguage("mr-IN", "Marathi", "मराठी", True),
    IndianLanguage("pa-IN", "Punjabi", "ਪੰਜਾਬੀ", True),
    IndianLanguage("ta-IN", "Tamil", "தமிழ்", True),
    IndianLanguage("te-IN", "Telugu", "తెలుగు", True),
    # Text-only: supported by Sarvam translation, not by Gnani speech.
    IndianLanguage("od-IN", "Odia", "ଓଡ଼ିଆ", False),
    IndianLanguage("ur-IN", "Urdu", "اردو", False),
    IndianLanguage("as-IN", "Assamese", "অসমীয়া", False),
    IndianLanguage("ne-IN", "Nepali", "नेपाली", False),
    IndianLanguage("sa-IN", "Sanskrit", "संस्कृतम्", False),
    IndianLanguage("kok-IN", "Konkani", "कोंकणी", False),
    IndianLanguage("mai-IN", "Maithili", "मैथिली", False),
    IndianLanguage("doi-IN", "Dogri", "डोगरी", False),
    IndianLanguage("brx-IN", "Bodo", "बड़ो", False),
    IndianLanguage("mni-IN", "Manipuri", "ꯃꯤꯇꯩꯂꯣꯟ", False),
    IndianLanguage("sat-IN", "Santali", "ᱥᱟᱱᱛᱟᱲᱤ", False),
    IndianLanguage("ks-IN", "Kashmiri", "کٲشُر", False),
    IndianLanguage("sd-IN", "Sindhi", "سنڌي", False),
)

SARVAM_TRANSLATION_LANGUAGE_CODES = frozenset(language.code for language in INDIAN_LANGUAGES)
GNANI_VOICE_LANGUAGE_CODES = frozenset(language.code for language in INDIAN_LANGUAGES if language.voice)
TEXT_ONLY_LANGUAGE_CODES = SARVAM_TRANSLATION_LANGUAGE_CODES - GNANI_VOICE_LANGUAGE_CODES

# Codes other systems may send for the same language.
LANGUAGE_ALIASES = {
    "or": "od",  # Odia: ISO 639-1 "or", Sarvam uses "od-IN"
}


def normalize_language_code(language_code: str | None) -> str | None:
    """Return a well-formed ``xx-IN`` style code, or None if it is not usable.

    Accepts bare codes (``hi``), underscores (``ta_IN``), any letter case,
    Gnani Hinglish (``hi-en``), and the ISO alias ``or`` for Odia. The result
    is not checked against the supported list; callers decide that.
    """

    if not isinstance(language_code, str):
        return None
    raw = language_code.strip().replace("_", "-")
    if not raw:
        return None
    parts = raw.split("-")
    if len(parts) > 2:
        return None
    language = LANGUAGE_ALIASES.get(parts[0].lower(), parts[0].lower())
    region = parts[1].upper() if len(parts) > 1 else "IN"
    if region == "EN":  # Gnani "hi-en" (Hinglish) -> Hindi
        region = "IN"
    normalized = f"{language}-{region}"
    if not re.fullmatch(r"[a-z]{2,3}-[A-Z]{2}", normalized):
        return None
    return normalized


def is_translation_language(language_code: str | None) -> bool:
    """True when Sarvam Translate supports this language (English included)."""

    return normalize_language_code(language_code) in SARVAM_TRANSLATION_LANGUAGE_CODES


def supports_voice(language_code: str | None) -> bool:
    """True when Gnani can transcribe and read aloud this language."""

    return normalize_language_code(language_code) in GNANI_VOICE_LANGUAGE_CODES


def language_capabilities() -> list[dict[str, str | bool]]:
    """Public list of supported languages with text and voice capability flags."""

    return [
        {
            "code": language.code,
            "english_name": language.english_name,
            "native_name": language.native_name,
            "translation": True,
            "voice": language.voice,
        }
        for language in INDIAN_LANGUAGES
    ]
