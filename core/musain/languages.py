"""Languages a shared item or a task can be written in. Shared by the server and the plugin.

Every item and every task names its language; there is no default, so nothing is assumed to be English.
The site's own words are in English for now. To add a language: add its ISO 639-1 code here.
"""

# code -> name as its speakers write it, then in English
LANGUAGES = {
    "en": "English", "fr": "Français (French)", "es": "Español (Spanish)", "de": "Deutsch (German)",
    "it": "Italiano (Italian)", "pt": "Português (Portuguese)", "nl": "Nederlands (Dutch)",
    "ca": "Català (Catalan)", "pl": "Polski (Polish)", "cs": "Čeština (Czech)", "sv": "Svenska (Swedish)",
    "da": "Dansk (Danish)", "no": "Norsk (Norwegian)", "fi": "Suomi (Finnish)", "el": "Ελληνικά (Greek)",
    "tr": "Türkçe (Turkish)", "ru": "Русский (Russian)", "uk": "Українська (Ukrainian)",
    "ar": "العربية (Arabic)", "he": "עברית (Hebrew)", "fa": "فارسی (Persian)", "hi": "हिन्दी (Hindi)",
    "bn": "বাংলা (Bengali)", "ur": "اردو (Urdu)", "zh": "中文 (Chinese)", "ja": "日本語 (Japanese)",
    "ko": "한국어 (Korean)", "vi": "Tiếng Việt (Vietnamese)", "id": "Bahasa Indonesia (Indonesian)",
    "th": "ไทย (Thai)", "sw": "Kiswahili (Swahili)",
    "mul": "Several languages",
}


def name(code):
    """The language's name, or the code itself for an unknown one (older rows have none: '')."""
    return LANGUAGES.get(code or "", code or "")


def valid(code):
    return isinstance(code, str) and code in LANGUAGES
