"""
tools/make_dark_css.py - version 1.10: builds static/dark.css, the dark look of the whole site, from the normal CSS files.

Every colour of every rule is turned around (light backgrounds become dark, dark text becomes light) while the hue is
kept, so the brand colours stay recognisable. Strong colours of buttons and badges are kept as they are.
The rules apply when the visitor chose "Dark" (body[data-theme=dark]) or when the device is in dark mode and the
visitor chose nothing (body[data-theme=auto]).

    python tools/make_dark_css.py          (run again after changing a CSS file)
"""

import colorsys
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(HERE, "..", "static")
FILES = ["style.css", "superapp.css", "tickets.css", "world.css", "v6.css", "v8.css", "admin.css", "v10.css"]
BACK = ("background", "background-color", "background-image", "--bg", "--white", "--line", "fill", "-webkit-box-shadow")
LINE = ("border", "border-top", "border-bottom", "border-left", "border-right", "border-color", "outline",
        "border-bottom-color", "border-top-color", "border-left-color", "border-right-color", "--line")
TEXT = ("color", "--text", "--muted", "stroke", "caret-color", "--link", "-webkit-text-fill-color")
VAR = re.compile(r"var\((--[\w-]+)(?:,\s*(#[0-9a-fA-F]{3,8}))?\)")
ROOT = {}                                  # colour variables of :root that stay as they are (--navy, --green, --orange ...)
COLOR = re.compile(r"#[0-9a-fA-F]{3,8}\b|rgba?\([^)]*\)|(?<!--)\bwhite\b|(?<!--)\bblack\b")


def parse(c):
    if c == "white":
        return 1, 1, 1, None
    if c == "black":
        return 0, 0, 0, None
    if c.startswith("#"):
        h = c[1:]
        if len(h) in (3, 4):
            h = "".join(x * 2 for x in h)
        r, g, b = (int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))
        a = int(h[6:8], 16) / 255 if len(h) == 8 else None
        return r, g, b, a
    nums = [float(x.strip().rstrip("%")) for x in c[c.index("(") + 1:-1].replace("/", ",").split(",") if x.strip()]
    r, g, b = (n / 255 for n in nums[:3])
    return r, g, b, (nums[3] if len(nums) > 3 else None)


def fmt(r, g, b, a):
    if a is None:
        return "#%02x%02x%02x" % tuple(round(max(0, min(1, x)) * 255) for x in (r, g, b))
    return "rgba(%d, %d, %d, %.2f)" % (round(r * 255), round(g * 255), round(b * 255), a)


def turn(c, kind):
    r, g, b, a = parse(c)
    h, l, s = colorsys.rgb_to_hls(r, g, b)
    strong = s > 0.45 and 0.28 < l < 0.72
    if kind == "back":
        if strong:
            return c                                         # orange buttons, green badges ...
        if a is not None and a < 0.5:                        # see-through veils and shadows stay as they are
            return c
        l = 0.09 + (1 - l) * 0.55 if l > 0.5 else min(0.30, l * 0.9)
        s = min(s, 0.35)
    elif kind == "line":
        if strong:
            return c
        l = 0.20 + (1 - l) * 0.35 if l > 0.5 else 0.30 + l * 0.4
        s = min(s, 0.25)
    else:
        if strong and l < 0.5:
            l = 0.62                                         # coloured text: lighter, same colour
        elif l < 0.6:
            l = 0.93 - l * 0.55
        s = min(s, 0.8)
    return fmt(*colorsys.hls_to_rgb(h, l, s), a)


def kind_of(prop):
    if prop in BACK or prop.startswith("background"):
        return "back"
    if prop in LINE or prop.startswith("border"):
        return "line"
    if prop in TEXT:
        return "text"
    return None


def scope(selectors, mode):
    out = []
    for sel in selectors.split(","):
        sel = sel.strip()
        if not sel:
            continue
        if sel in (":root", "html", "body"):
            out.append(f"body[data-theme={mode}]")
        elif sel.startswith("body"):
            out.append(f"body[data-theme={mode}]" + sel[4:])
        else:
            out.append(f"body[data-theme={mode}] {sel}")
    return ", ".join(out)


def rules(css):
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    pos, out = 0, []
    while True:
        m = re.search(r"([^{}]+)\{", css[pos:])
        if not m:
            break
        head = m.group(1).strip()
        start = pos + m.end()
        if head.startswith("@media") or head.startswith("@supports"):
            depth, i = 1, start
            while depth and i < len(css):
                depth += {"{": 1, "}": -1}.get(css[i], 0)
                i += 1
            if "print" not in head:
                out += [(head, s, b) for _, s, b in rules(css[start:i - 1])]
            pos = i
            continue
        end = css.index("}", start)
        if not head.startswith("@"):
            out.append((None, head, css[start:end]))
        pos = end + 1
    return out


def luminance(c):
    r, g, b, _ = parse(c)
    f = lambda x: x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4
    return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b)


def light_kept_background(body):
    """True when the rule keeps a light background in the dark look (a yellow button): its dark text must stay."""
    for d in body.split(";"):
        if ":" not in d:
            continue
        prop, val = (x.strip() for x in d.split(":", 1))
        if kind_of(prop) != "back":
            continue
        m = VAR.search(val)
        colours = [ROOT[m.group(1)]] if m and m.group(1) in ROOT else []
        colours += [c for c in COLOR.findall(val) if turn(c, "back") == c and not c.startswith("rgba")]
        if any(luminance(c) > 0.4 for c in colours):
            return True
    return False


def build():
    blocks = []
    for media, sel, body in rules(open(os.path.join(STATIC, "style.css"), encoding="utf-8").read()):
        if sel.strip() == ":root" and not media:
            for d in body.split(";"):
                if ":" in d:
                    name, val = (x.strip() for x in d.split(":", 1))
                    if name.startswith("--") and name not in TEXT + BACK and re.fullmatch(r"#[0-9a-fA-F]{3,8}", val):
                        ROOT[name] = val
    for name in FILES:
        path = os.path.join(STATIC, name)
        if not os.path.exists(path):
            continue
        for media, sel, body in rules(open(path, encoding="utf-8").read()):
            decls = []
            keep_text = light_kept_background(body)
            for d in body.split(";"):
                if ":" not in d:
                    continue
                prop, val = d.split(":", 1)
                prop, val = prop.strip(), val.strip()
                k = kind_of(prop)
                # The default conversion leaves small purple labels below 4.5:1.
                if prop == "color" and sel in {".reward .cost", ".quiz-timer", ".st-packed"}:
                    decls.append("color: #c4a4ff")
                    continue
                if k == "text" and keep_text:                 # dark text on a yellow button stays dark
                    continue
                if k == "text" and VAR.search(val):           # var(--navy), var(--green) ... as text: a light variant
                    new = VAR.sub(lambda m: turn(ROOT[m.group(1)], "text") if m.group(1) in ROOT else
                                  (turn(m.group(2), "text") if m.group(2) else m.group(0)), val)
                    if new != val:
                        decls.append(f"{prop}: {new}")
                    continue
                if not k or not COLOR.search(val) or "url(" in val:
                    continue
                decls.append(f"{prop}: {COLOR.sub(lambda m: turn(m.group(0), k), val)}")
            if decls:
                blocks.append((media, sel, "; ".join(decls)))
    out = ["/* made by tools/make_dark_css.py - do not edit by hand */"]
    for mode, wrap in (("dark", None), ("auto", "@media (prefers-color-scheme: dark)")):
        lines = []
        for media, sel, decls in blocks:
            rule = f"{scope(sel, mode)} {{ {decls} }}"
            lines.append(f"{media} {{ {rule} }}" if media else rule)
        if mode == "dark":
            out += lines
        else:                                  # nested @media is fine in every current browser
            out.append(wrap + " {\n" + "\n".join(lines) + "\n}")
    extra = []
    seen = set()                                # colours written in style="" of the templates
    for root, _, files in os.walk(os.path.join(HERE, "..", "templates")):
        for name in files:
            text = open(os.path.join(root, name), encoding="utf-8").read()
            for prop, colour in re.findall(r"(?<![\w-])(background|color)\s*:\s*(#[0-9a-fA-F]{3,6})\b", text):
                if (prop, colour) in seen:
                    continue
                seen.add((prop, colour))
                new = turn(colour, "back" if prop == "background" else "text")
                if new.lower() != colour.lower():
                    css_prop = "background-color" if prop == "background" else "color"
                    extra.append(f"[style*=\"{prop}:{colour}\"] {{ {css_prop}: {new} !important; }}")
    extra += ["#main p a:not(.btn), #main li a:not(.btn), #main td a:not(.btn) { text-decoration: underline; }",
              "img:not([src$='.svg']) { filter: brightness(.92); }", "video { filter: brightness(.92); }",
             "input, select, textarea { color-scheme: dark; }", ".leaflet-tile { filter: brightness(.75) contrast(1.1); }"]
    for mode in ("dark", "auto"):
        lines = [scope(r.split("{")[0], mode) + " {" + r.split("{", 1)[1] for r in extra]
        out.append("\n".join(lines) if mode == "dark" else "@media (prefers-color-scheme: dark) {\n" + "\n".join(lines) + "\n}")
    out.append("body[data-theme=dark], body[data-theme=dark] * { color-scheme: dark; }")
    # "only light": a browser with its own dark mode (Chrome "darken websites", Samsung Internet, Yandex) leaves the page alone
    out.append("body[data-theme=light], body[data-theme=light] * { color-scheme: only light; }")
    with open(os.path.join(STATIC, "dark.css"), "w", encoding="utf-8") as f:
        f.write("\n".join(out) + "\n")
    return len(blocks)


if __name__ == "__main__":
    print(f"static/dark.css: {build()} rules turned dark")
