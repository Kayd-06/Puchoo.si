import { describe, expect, it } from 'vitest';
import {
  APP_LANGUAGES,
  findLanguage,
  languageLabel,
  normalizeLanguageCode,
  speechLanguageOrFallback,
  supportsVoice,
} from '../languages';

const VOICE_CODES = [
  'en-IN',
  'hi-IN',
  'bn-IN',
  'gu-IN',
  'kn-IN',
  'ml-IN',
  'mr-IN',
  'pa-IN',
  'ta-IN',
  'te-IN',
];
const TEXT_ONLY = {
  'od-IN': 'ଓଡ଼ିଆ (Odia)',
  'ur-IN': 'اردو (Urdu)',
  'as-IN': 'অসমীয়া (Assamese)',
  'ne-IN': 'नेपाली (Nepali)',
  'sa-IN': 'संस्कृतम् (Sanskrit)',
  'kok-IN': 'कोंकणी (Konkani)',
  'mai-IN': 'मैथिली (Maithili)',
  'doi-IN': 'डोगरी (Dogri)',
  'brx-IN': 'बड़ो (Bodo)',
  'mni-IN': 'ꯃꯤꯇꯩꯂꯣꯟ (Manipuri)',
  'sat-IN': 'ᱥᱟᱱᱛᱟᱲᱤ (Santali)',
  'ks-IN': 'کٲشُر (Kashmiri)',
  'sd-IN': 'سنڌي (Sindhi)',
};

describe('supported Indian languages', () => {
  it('lists English and all 22 scheduled Indian languages once', () => {
    const codes = APP_LANGUAGES.map((language) => language.code);
    expect(codes).toHaveLength(23);
    expect(new Set(codes).size).toBe(23);
    expect(codes.filter((code) => VOICE_CODES.includes(code))).toEqual(VOICE_CODES);
    expect(codes.filter((code) => !VOICE_CODES.includes(code)).sort()).toEqual(
      Object.keys(TEXT_ONLY).sort(),
    );
  });

  it('shows native script with the English name', () => {
    expect(languageLabel('ta-IN')).toBe('தமிழ் (Tamil)');
    expect(languageLabel('en-IN')).toBe('English');
    for (const [code, label] of Object.entries(TEXT_ONLY)) {
      expect(languageLabel(code)).toBe(label);
    }
  });

  it('marks Gnani voice languages and keeps text-only languages text-only', () => {
    for (const code of VOICE_CODES) expect(supportsVoice(code)).toBe(true);
    for (const code of Object.keys(TEXT_ONLY)) {
      expect(supportsVoice(code)).toBe(false);
      expect(findLanguage(code).voice).toBe(false);
    }
  });

  it.each([
    ['or-IN', 'od-IN'],
    ['or', 'od-IN'],
    ['OD_in', 'od-IN'],
    [' ur-IN ', 'ur-IN'],
    ['hi-en', 'hi-IN'],
    ['kok', 'kok-IN'],
  ])('normalizes %s to %s', (input, expected) => {
    expect(normalizeLanguageCode(input)).toBe(expected);
    expect(findLanguage(input)?.code).toBe(expected);
  });

  it('reads text-only answers aloud in English and keeps voice languages', () => {
    expect(speechLanguageOrFallback('od-IN')).toBe('en-IN');
    expect(speechLanguageOrFallback('or-IN')).toBe('en-IN');
    expect(speechLanguageOrFallback('ur-IN')).toBe('en-IN');
    expect(speechLanguageOrFallback('sat-IN')).toBe('en-IN');
    expect(speechLanguageOrFallback('ta-IN')).toBe('ta-IN');
    expect(speechLanguageOrFallback(null)).toBe('en-IN');
    expect(speechLanguageOrFallback('fr-FR')).toBe('en-IN');
  });

  it('keeps unknown codes readable', () => {
    expect(languageLabel('xx-IN')).toBe('xx-IN');
    expect(languageLabel(null)).toBe('');
  });
});
