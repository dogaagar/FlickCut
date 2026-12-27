"""
website/build_hero3d_css.py - writes website/hero3d.css: the small set of Tailwind-style utility classes that
hero3d.html uses (so the page needs no Tailwind script from the internet). Run it after adding classes:
    python website/build_hero3d_css.py
"""

import re
from pathlib import Path

SITE = Path(__file__).resolve().parent
SP = {"0": "0", "0.5": ".125rem", "1": ".25rem", "1.5": ".375rem", "2": ".5rem", "2.5": ".625rem", "3": ".75rem",
      "3.5": ".875rem", "4": "1rem", "5": "1.25rem", "10": "2.5rem", "11": "2.75rem", "14": "3.5rem", "px": "1px",
      "1/2": "50%", "full": "100%", "screen": "100vw"}


def esc(c: str) -> str:
    return re.sub(r"([^a-zA-Z0-9_-])", r"\\\1", c)


def arb(v: str) -> str:
    return v.replace("_", " ")


def decl(c: str) -> str | None:
    fixed = {
        "absolute": "position:absolute", "relative": "position:relative", "fixed": "position:fixed",
        "block": "display:block", "flex": "display:flex", "inline-flex": "display:inline-flex",
        "inline-block": "display:inline-block", "hidden": "display:none", "flex-col": "flex-direction:column",
        "flex-wrap": "flex-wrap:wrap", "items-center": "align-items:center", "items-end": "align-items:flex-end",
        "items-baseline": "align-items:baseline", "justify-between": "justify-content:space-between",
        "justify-center": "justify-content:center", "self-start": "align-self:flex-start",
        "inset-0": "inset:0", "inset-y-0": "top:0;bottom:0", "overflow-hidden": "overflow:hidden",
        "overflow-visible": "overflow:visible", "overflow-x-auto": "overflow-x:auto",
        "pointer-events-none": "pointer-events:none", "cursor-pointer": "cursor:pointer", "select-none": "user-select:none",
        "rounded-full": "border-radius:9999px", "rounded-lg": "border-radius:.5rem", "rounded-xl": "border-radius:.75rem",
        "rounded-2xl": "border-radius:1rem", "border": "border-width:1px", "border-b": "border-bottom-width:1px",
        "border-l": "border-left-width:1px", "border-dashed": "border-style:dashed", "border-current": "border-color:currentColor",
        "bg-current": "background-color:currentColor", "bg-black/65": "background-color:rgb(0 0 0/.65)",
        "font-bold": "font-weight:700", "font-semibold": "font-weight:600", "font-medium": "font-weight:500",
        "uppercase": "text-transform:uppercase", "tracking-wider": "letter-spacing:.05em",
        "tracking-widest": "letter-spacing:.1em", "leading-none": "line-height:1", "leading-relaxed": "line-height:1.625",
        "text-xs": "font-size:.75rem;line-height:1rem", "whitespace-pre-wrap": "white-space:pre-wrap",
        "break-all": "word-break:break-all", "opacity-80": "opacity:.8", "origin-bottom": "transform-origin:bottom",
        "origin-left": "transform-origin:left", "will-change-transform": "will-change:transform",
        "h-screen": "height:100vh", "max-w-lg": "max-width:32rem", "shadow-2xl": "box-shadow:0 25px 50px -12px rgb(0 0 0/.25)",
        "backdrop-blur-sm": "backdrop-filter:blur(4px);-webkit-backdrop-filter:blur(4px)",
        "transition": "transition-property:color,background-color,border-color,opacity,box-shadow,transform;transition-duration:.15s",
        "transition-all": "transition-property:all;transition-duration:.15s", "duration-500": "transition-duration:.5s",
        "-translate-x-1/2": "transform:translateX(-50%)", "accent-[#ff2a3c]": "accent-color:#ff2a3c",
        "z-20": "z-index:20", "z-30": "z-index:30", "z-40": "z-index:40", "z-50": "z-index:50",
    }
    if c in fixed:
        return fixed[c]
    m = re.fullmatch(r"(-?)(ml|mt|left|right|top|bottom|gap|p|px|py|pb|pl|w|h)-(\[[^\]]+\]|[\d./]+|px|full|screen)", c)
    if m:
        neg, k, v = m.groups()
        val = arb(v[1:-1]) if v.startswith("[") else SP.get(v)
        if val is None:
            return None
        if neg:
            val = f"-{val}"
        props = {"ml": ["margin-left"], "mt": ["margin-top"], "left": ["left"], "right": ["right"], "top": ["top"],
                 "bottom": ["bottom"], "gap": ["gap"], "p": ["padding"], "px": ["padding-left", "padding-right"],
                 "py": ["padding-top", "padding-bottom"], "pb": ["padding-bottom"], "pl": ["padding-left"],
                 "w": ["width"], "h": ["height"]}[k]
        return ";".join(f"{p}:{val}" for p in props)
    m = re.fullmatch(r"(bg|text|border)-\[(.+)\]", c)
    if m:
        k, v = m.groups()
        v = arb(v)
        if k == "text":
            return f"font-size:{v}" if re.match(r"^[\d.]+px$", v) else f"color:{v}"
        return {"bg": f"background-color:{v}", "border": f"border-color:{v}"}[k]
    m = re.fullmatch(r"rounded-\[(.+)\]", c)
    if m:
        return f"border-radius:{m.group(1)}"
    m = re.fullmatch(r"shadow-\[(.+)\]", c)
    if m:
        return f"box-shadow:{arb(m.group(1))}"
    return None


PREFLIGHT = ("*,::before,::after{box-sizing:border-box;border:0 solid}"
             "button{font:inherit;color:inherit;background:transparent;padding:0;cursor:pointer}"
             "pre,p,h2{margin:0}svg,canvas{display:block}")


def main():
    html = (SITE / "hero3d.html").read_text(encoding="utf-8")
    classes = set()
    for m in re.finditer(r'class="([^"]*)"', html):
        classes.update(t for t in m.group(1).split() if t and not t.startswith("$"))
    rules, unknown = [], []
    for c in sorted(classes):
        variant = None
        base = c
        for pre in ("lg:", "sm:", "hover:", "active:"):
            if c.startswith(pre):
                variant, base = pre[:-1], c[len(pre):]
        d = decl(base) if base != "scale-95" else "transform:scale(.95)"
        if d is None:
            unknown.append(c)
            continue
        sel = "." + esc(c)
        if variant == "hover":
            rules.append(f"{sel}:hover{{{d}}}")
        elif variant == "active":
            rules.append(f"{sel}:active{{{d}}}")
        elif variant == "lg":
            rules.append(f"@media (min-width:760px){{{sel}{{{d}}}}}")   # "lg": the phone + side cards fit from 760 px
        elif variant == "sm":
            rules.append(f"@media (min-width:640px){{{sel}{{{d}}}}}")
        else:
            rules.append(f"{sel}{{{d}}}")
    # responsive rules must win over the plain ones they override (e.g. hidden + lg:flex)
    rules.sort(key=lambda r: r.startswith("@media"))
    (SITE / "hero3d.css").write_text(PREFLIGHT + "\n" + "\n".join(rules) + "\n", encoding="utf-8")
    print(f"{len(rules)} rules; component classes left to the page's own CSS: {' '.join(unknown)}")


if __name__ == "__main__":
    main()
