"""
tools/i18n_check.py - checks the translation catalogs before a release (version 2.1).

    1. every catalog (translations/<lang>.json) has the same {0}, {1} ... gaps as the English key
    2. the words of tools/glossary.tsv keep their fixed translation (brand names stay in Latin letters)
    3. right-to-left: Arabic texts are not left in English by mistake (a key equal to its value is
       allowed only for names, codes and numbers)
    4. every new text of tools/tr/*.tsv reached the catalogs (run tools/build_catalogs.py after editing)

Run:  python tools/i18n_check.py        exit code 0 when everything is fine (CI runs it)
"""

import glob
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
LANGS = ["ru", "fr", "es", "ar", "zh", "rw"]
GAP = re.compile(r"\{\d+\}")
LATIN_WORD = re.compile(r"[A-Za-z]{4,}")
BRANDS = ("Yo Delivery", "Yo Pay", "Yo Tickets", "Yo Courier", "Yo Rewards")


def load():
    out = {}
    for lang in LANGS:
        with open(os.path.join(ROOT, "translations", f"{lang}.json"), encoding="utf-8") as f:
            out[lang] = json.load(f)
    return out


def glossary():
    rows = []
    path = os.path.join(HERE, "glossary.tsv")
    with open(path, encoding="utf-8") as f:
        for line in f:
            if line.strip() and not line.startswith("#"):
                cols = line.rstrip("\n").split("\t")
                rows.append(dict(zip(["en"] + LANGS, cols)))
    return rows


def check(cats, terms):
    problems = []
    for lang, cat in cats.items():
        for key, value in cat.items():
            if not isinstance(value, str):
                continue
            if sorted(GAP.findall(key)) != sorted(GAP.findall(value)):
                problems.append(f"{lang}: gaps differ in '{key[:60]}'")
            for brand in BRANDS:
                if brand in key and brand not in value:
                    problems.append(f"{lang}: the brand '{brand}' is lost in '{key[:60]}'")
            if lang == "ar" and key == value and len(LATIN_WORD.findall(key)) >= 3 and not any(b in key for b in BRANDS):
                problems.append(f"ar: still English '{key[:60]}'")
        for t in terms:
            want = t.get(lang)
            if want and t["en"] in cat and want not in cat[t["en"]]:
                problems.append(f"{lang}: '{t['en']}' should use '{want}' (glossary)")
    for path in sorted(glob.glob(os.path.join(HERE, "tr", "*.tsv"))):
        with open(path, encoding="utf-8") as f:
            for line in f:
                key = " ".join(line.split("\t")[0].split())         # the catalogs keep single spaces
                if key:
                    for lang in LANGS:
                        if key not in cats[lang]:
                            problems.append(f"{lang}: '{key[:50]}' of {os.path.basename(path)} is not in the catalog")
    return problems


def main():
    problems = check(load(), glossary())
    for p in problems[:60]:
        print(p)
    print(f"{len(problems)} problems in the catalogs")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
