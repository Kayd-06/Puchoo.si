// Languages Puchoo.si can answer in. Keep in sync with apps/core/indian_languages.py.
//
// Sarvam Translate supports English and all 22 scheduled Indian languages.
// Gnani speech (recording and read-aloud) supports only English and nine Indian
// languages, so the other languages are text-only: typed questions and answers
// work, and read-aloud falls back to English.
export const APP_LANGUAGES = [
  { code: 'en-IN', native: 'English', english: 'English', voice: true },
  { code: 'hi-IN', native: 'हिन्दी', english: 'Hindi', voice: true },
  { code: 'bn-IN', native: 'বাংলা', english: 'Bengali', voice: true },
  { code: 'gu-IN', native: 'ગુજરાતી', english: 'Gujarati', voice: true },
  { code: 'kn-IN', native: 'ಕನ್ನಡ', english: 'Kannada', voice: true },
  { code: 'ml-IN', native: 'മലയാളം', english: 'Malayalam', voice: true },
  { code: 'mr-IN', native: 'मराठी', english: 'Marathi', voice: true },
  { code: 'pa-IN', native: 'ਪੰਜਾਬੀ', english: 'Punjabi', voice: true },
  { code: 'ta-IN', native: 'தமிழ்', english: 'Tamil', voice: true },
  { code: 'te-IN', native: 'తెలుగు', english: 'Telugu', voice: true },
  // Text-only languages (Sarvam translation, no Gnani voice).
  { code: 'od-IN', native: 'ଓଡ଼ିଆ', english: 'Odia', voice: false },
  { code: 'ur-IN', native: 'اردو', english: 'Urdu', voice: false },
  { code: 'as-IN', native: 'অসমীয়া', english: 'Assamese', voice: false },
  { code: 'ne-IN', native: 'नेपाली', english: 'Nepali', voice: false },
  { code: 'sa-IN', native: 'संस्कृतम्', english: 'Sanskrit', voice: false },
  { code: 'kok-IN', native: 'कोंकणी', english: 'Konkani', voice: false },
  { code: 'mai-IN', native: 'मैथिली', english: 'Maithili', voice: false },
  { code: 'doi-IN', native: 'डोगरी', english: 'Dogri', voice: false },
  { code: 'brx-IN', native: 'बड़ो', english: 'Bodo', voice: false },
  { code: 'mni-IN', native: 'ꯃꯤꯇꯩꯂꯣꯟ', english: 'Manipuri', voice: false },
  { code: 'sat-IN', native: 'ᱥᱟᱱᱛᱟᱲᱤ', english: 'Santali', voice: false },
  { code: 'ks-IN', native: 'کٲشُر', english: 'Kashmiri', voice: false },
  { code: 'sd-IN', native: 'سنڌي', english: 'Sindhi', voice: false },
].map((language) => ({
  ...language,
  label:
    language.native === language.english
      ? language.english
      : `${language.native} (${language.english})`,
}));

const LANGUAGE_ALIASES = { or: 'od' }; // Odia: ISO 639-1 "or", Sarvam uses "od-IN"

export function normalizeLanguageCode(languageCode) {
  if (typeof languageCode !== 'string') return null;
  const raw = languageCode.trim().replace(/_/g, '-');
  if (!raw) return null;
  const parts = raw.split('-');
  if (parts.length > 2) return null;
  const language = LANGUAGE_ALIASES[parts[0].toLowerCase()] || parts[0].toLowerCase();
  let region = parts.length > 1 ? parts[1].toUpperCase() : 'IN';
  if (region === 'EN') region = 'IN'; // Gnani "hi-en" (Hinglish)
  const normalized = `${language}-${region}`;
  return /^[a-z]{2,3}-[A-Z]{2}$/.test(normalized) ? normalized : null;
}

export function findLanguage(languageCode) {
  const normalized = normalizeLanguageCode(languageCode);
  return APP_LANGUAGES.find((language) => language.code === normalized) || null;
}

export function languageLabel(languageCode) {
  return findLanguage(languageCode)?.label || languageCode || '';
}

export function supportsVoice(languageCode) {
  return Boolean(findLanguage(languageCode)?.voice);
}

export function speechLanguageOrFallback(languageCode, fallback = 'en-IN') {
  const language = findLanguage(languageCode);
  return language?.voice ? language.code : fallback;
}
