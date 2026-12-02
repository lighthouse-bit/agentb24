"""One-off generator for data/tools_config.json (see scripts/)."""
import json, re, pathlib
from collections import Counter

root = pathlib.Path(".")
sitemap = (root / "sitemap.xml").read_text(encoding="utf-8", errors="ignore")
paths = sorted({m.group(1) for m in re.finditer(r"https://agentb24\.com/(tools/[a-z0-9\-]+\.html)", sitemap)})
prior = {n: 0.9 for n in ("text-tools", "calculators", "converters", "pdf-tools", "image-tools",
                          "developer-tools", "youtube-tools", "media-tools", "email-tools",
                          "education-tools")}


def classify(html: str) -> dict:
    return {
        "file": bool(re.search(r'type="file"', html)),
        "textarea": bool(re.search(r'<textarea[^>]*?id="', html)),
        "number": bool(re.search(r'type="number"', html)),
        "range": bool(re.search(r'type="range"', html)),
        "select": bool(re.search(r'<select[^>]*?id="', html)),
        "text": bool(re.search(r'type="(text|url|email|tel|date|password)"', html)),
        "js": next((slug for script, slug in (("education-tools.js", "education"),
                                              ("media-extra-tools.js", "media_extra"),
                                              ("image-extra-tools.js", "image_extra"),
                                              ("developer-extra-tools.js", "developer_extra"))
                    if script in html), None),
    }


tools = []
for path in paths:
    name = path.split("/")[-1].replace(".html", "")
    file = root / "tools" / f"{name}.html"
    if not file.exists():
        continue
    html = file.read_text(encoding="utf-8", errors="ignore")
    flags = classify(html)
    title = re.search(r"<title>(.*?)</title>", html, re.S)
    if flags["js"] == "developer_extra":
        kind = "js_developer"
    elif flags["js"] == "media_extra":
        kind = "js_media"
    elif flags["js"] == "education":
        kind = "js_education"
    elif flags["js"] == "image_extra":
        kind = "js_image"
    elif flags["file"]:
        kind = "upload"
    elif flags["textarea"]:
        kind = "textarea"
    elif flags["range"]:
        kind = "slider"
    elif flags["number"]:
        kind = "numbers"
    elif flags["text"]:
        kind = "fields"
    else:
        kind = "browse"
    base = prior.get(name, 0.5)
    tools.append({
        "slug": name, "path": path,
        "title": title.group(1).strip() if title else name,
        "kind": kind,
        "traffic_score": round(base, 3),
        "inventory_score": round(min(1.0, base + (0.25 if kind in {"textarea", "numbers", "slider", "fields"} else 0.05)), 3),
        "elements": {k: flags[k] for k in ("text", "number", "textarea", "range", "select", "file")},
    })

payload = {"generated_from": "sitemap.xml + tools/*.html", "tools": tools}
(root / "data" / "tools_config.json").write_bytes(json.dumps(payload, indent=2).encode("utf-8"))
print(len(tools), "tools")
print(Counter(t["kind"] for t in tools))
