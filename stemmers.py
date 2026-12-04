"""
stemmers.py - version 2.1: word stems for the search in every language of the site.

Version 1.10 had a tiny stemmer of its own (English -s/-ed/-ing and a few Russian endings). Version 2.1 uses the
Snowball stemmers (the "snowballstemmer" package, pure Python): English, Russian, French, Spanish and Arabic, and Hindi
for Devanagari words. The language of a single word is guessed from its letters:
    Cyrillic -> Russian, Arabic letters -> Arabic, Devanagari -> Hindi,
    Latin with French or Spanish letters (é, è, ç, ñ, ...) -> French / Spanish, other Latin words -> English.
Chinese has no spaces between words, so a Chinese text is cut into pairs of characters (bigrams) by words_zh().
Kinyarwanda has no Snowball stemmer: its words stay as they are (they are still found, only without endings).
Without the package the old small stemmer of version 1.10 is used, so nothing breaks.
"""

import re

try:
    import snowballstemmer
except ImportError:                                   # pragma: no cover - the old stemmer works without it
    snowballstemmer = None

_CACHE = {}
_FR = set("éèêëàâîïôûùüÿçœæ")
_ES = set("ñáíóú¿¡")
_CJK = re.compile(r"[一-鿿]+")


def _stemmer(lang):
    if snowballstemmer is None:
        return None
    if lang not in _CACHE:
        _CACHE[lang] = snowballstemmer.stemmer(lang)
    return _CACHE[lang]


def language_of(word):
    """english, russian, french, spanish, arabic, hindi, chinese or '' (unknown script)."""
    for ch in word:
        o = ord(ch)
        if 0x0400 <= o <= 0x04FF:
            return "russian"
        if 0x0600 <= o <= 0x06FF:
            return "arabic"
        if 0x0900 <= o <= 0x097F:
            return "hindi"
        if 0x4E00 <= o <= 0x9FFF:
            return "chinese"
    letters = set(word)
    if letters & _ES:
        return "spanish"
    if letters & _FR:
        return "french"
    if re.fullmatch(r"[a-z]+", word):
        return "english"
    return ""


def stem(word, fallback=None):
    """The stem of one lower-case word. `fallback` is the old stemmer (used when Snowball is not installed)."""
    lang = language_of(word)
    if lang in ("", "chinese") or len(word) < 3:
        return word
    s = _stemmer(lang)
    if s is None:
        return fallback(word) if fallback else word
    out = s.stemWord(word)
    return out if len(out) >= 2 else word


def words_zh(text):
    """Pairs of Chinese characters: '运动鞋' -> ['运动', '动鞋'] (a single character stays as it is)."""
    out = []
    for run in _CJK.findall(str(text or "")):
        if len(run) == 1:
            out.append(run)
        out += [run[i:i + 2] for i in range(len(run) - 1)]
    return out


STOP_MORE = set(
    # French, Spanish, Kinyarwanda, Arabic and Chinese little words (version 1.10 had English and Russian)
    "le la les un une des du de et ou en au aux pour par sur avec est sont que qui dans ce cette mon ma mes "
    "el los las del y o al por para con es son que en un una mi mis su sus "
    "na ni mu ku kandi cyangwa iki ibi aba uyu iyo "
    "في من على إلى عن هذا هذه ما هل و أو "
    "的 了 和 是 在 我 你 吗 吧".split())
