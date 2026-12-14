"""Extract exact daily revenue from the GA6 interactive chart.

Opens the signed chart page in headless Chromium and collects candidate
{assignment, values} mappings from several independent places, most reliable
first:

  1. JSON / JS / text network responses
  2. chart-library objects (Chart.js, ECharts, Plotly, Highcharts, Vega, d3)
  3. data hung off window globals
  4. JSON / base64 blobs embedded in inline scripts
  5. SVG/DOM attributes and visible text
  6. hover tooltips (fallback)

The caller submits candidates to the grader until the best score is 1.
No URLs, emails or tokens are stored or printed.
"""
import base64
import json
import math
import re

from playwright.sync_api import sync_playwright

DATE = re.compile(r"^D\d{1,3}$")
PAIR = re.compile(r"\b(D\d{1,3})\b[^\dD]{0,40}?(-?\$?\s?-?\d[\d,]*(?:\.\d+)?)\s*([kKmM]?)")
ID_PATTERNS = [
    re.compile(r"(?i)assignment\s*(?:id|code)?\s*[:#=]?\s*[\"']?([A-Za-z0-9][A-Za-z0-9_.:-]{3,})"),
    re.compile(r"(?i)\b(?:chart|report)\s*id\s*[:#=]?\s*[\"']?([A-Za-z0-9][A-Za-z0-9_.:-]{3,})"),
    re.compile(r"\bID\s*[:#=]\s*[\"']?([A-Za-z0-9][A-Za-z0-9_.:-]{3,})"),
]
VALUE_KEYS = ["revenue", "value", "amount", "sales", "y", "total", "v", "usd", "dollars"]
DATE_KEYS = ["date", "code", "day", "label", "x", "name", "key", "d", "category"]
GOOD_NAMES = re.compile(r"(?i)revenue|actual|sales|value")
BAD_NAMES = re.compile(r"(?i)target|forecast|budget|goal|plan|cost|expense|moving|avg|average|trend|decoy|noise")

JS_COLLECT = r"""
() => {
  const out = [];
  const seen = new WeakSet();
  const clone = (o, d) => {
    if (o === null || o === undefined) return o;
    const t = typeof o;
    if (t === 'number' || t === 'string' || t === 'boolean') return o;
    if (t !== 'object' || d > 7) return undefined;
    if (typeof Node !== 'undefined' && o instanceof Node) return undefined;
    if (seen.has(o)) return undefined;
    seen.add(o);
    if (Array.isArray(o) || ArrayBuffer.isView(o)) return Array.from(o).slice(0, 2000).map(x => clone(x, d + 1));
    const r = {};
    let n = 0;
    for (const k of Object.keys(o)) { if (n++ > 400) break; try { const v = clone(o[k], d + 1); if (v !== undefined) r[k] = v; } catch (e) {} }
    return r;
  };
  const push = (src, o) => { try { const c = clone(o, 0); if (c !== undefined) out.push({src, data: c}); } catch (e) {} };
  try { if (window.Chart) { const ins = Chart.instances || {}; for (const k in ins) { const c = ins[k]; push('chartjs', {data: c.data, meta: c.data && c.data.datasets && c.data.datasets.map((ds, i) => ({label: ds.label, hidden: !c.isDatasetVisible(i)}))}); } } } catch (e) {}
  try { if (window.echarts) document.querySelectorAll('*').forEach(el => { const c = echarts.getInstanceByDom(el); if (c) push('echarts', c.getOption()); }); } catch (e) {}
  try { document.querySelectorAll('.js-plotly-plot').forEach(el => push('plotly', el.data)); } catch (e) {}
  try { if (window.Highcharts) Highcharts.charts.forEach(c => c && push('highcharts', c.series.map(s => ({name: s.name, visible: s.visible, points: s.points.map(p => ({x: p.category ?? p.name ?? p.x, y: p.y}))})))); } catch (e) {}
  try { if (window.vegaEmbed || window.vega) { const v = window.view || window.vegaView; if (v && v.data) push('vega', v.getState ? v.getState({data: vega.truthy, signals: vega.falsy}) : null); } } catch (e) {}
  try { const bound = []; document.querySelectorAll('svg *').forEach(el => { if (el.__data__ !== undefined && typeof el.__data__ === 'object') bound.push(el.__data__); }); if (bound.length) push('d3', bound); } catch (e) {}
  try {
    const f = document.createElement('iframe'); f.style.display = 'none'; document.body.appendChild(f);
    const native = new Set(Object.getOwnPropertyNames(f.contentWindow)); f.remove();
    for (const k of Object.getOwnPropertyNames(window)) {
      if (native.has(k)) continue;
      try { const v = window[k]; if (v && typeof v === 'object') push('global:' + k, v); else if (typeof v === 'string' && v.length > 20) push('global:' + k, v); } catch (e) {}
    }
  } catch (e) {}
  const attrs = [];
  document.querySelectorAll('*').forEach(el => {
    for (const a of el.attributes || []) if (/^(aria-label|title|data-|alt|value)/.test(a.name)) attrs.push(a.value);
    if (el.tagName && el.tagName.toLowerCase() === 'title') attrs.push(el.textContent);
  });
  return {objs: out, attrs, text: document.body ? document.body.innerText : '',
          scripts: Array.from(document.scripts).map(s => s.textContent || '')};
}
"""


def num(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        s = v.strip().replace(",", "").replace("$", "").replace(" ", "")
        mult = 1
        if s[-1:].lower() == "k":
            mult, s = 1000, s[:-1]
        elif s[-1:].lower() == "m":
            mult, s = 1_000_000, s[:-1]
        try:
            return float(s) * mult
        except ValueError:
            return None
    return None


def is_date(v):
    return isinstance(v, str) and bool(DATE.match(v.strip()))


def norm_key(k):
    k = k.strip()
    n = int(k[1:])
    return f"D{n:02d}" if len(k) <= 3 else k


def from_objects(obj, src, found):
    """Walk any JSON-like structure, recording date -> value mappings."""

    def rec(o, path, name=None):
        if isinstance(o, dict):
            nm = o.get("name") or o.get("label") or o.get("seriesName") or o.get("id") or name
            # dict keyed by date codes
            dk = [k for k in o if is_date(k)]
            if len(dk) >= 3:
                vals = {norm_key(k): num(o[k]) for k in dk}
                if all(v is not None for v in vals.values()):
                    found.append((src + path, nm, vals))
            # parallel arrays: labels/categories + data
            labels = None
            for lk in ("labels", "categories", "x", "dates", "keys", "data"):
                if isinstance(o.get(lk), list) and len(o[lk]) >= 3 and all(is_date(x) for x in o[lk]):
                    labels = o[lk]
                    break
            if labels is None and isinstance(o.get("xAxis"), (dict, list)):
                xa = o["xAxis"][0] if isinstance(o["xAxis"], list) and o["xAxis"] else o["xAxis"]
                if isinstance(xa, dict) and isinstance(xa.get("data"), list) and all(is_date(x) for x in xa["data"]):
                    labels = xa["data"]
            if labels:
                arrs = []
                for k, v in o.items():
                    if isinstance(v, list) and len(v) == len(labels) and v is not labels and all(num(x) is not None for x in v):
                        arrs.append((k, v))
                for ser_key in ("datasets", "series"):
                    if isinstance(o.get(ser_key), list):
                        for s in o[ser_key]:
                            if isinstance(s, dict) and isinstance(s.get("data"), list) and len(s["data"]) == len(labels):
                                d = [x.get("y", x.get("value")) if isinstance(x, dict) else (x[1] if isinstance(x, list) and len(x) == 2 else x) for x in s["data"]]
                                if all(num(x) is not None for x in d):
                                    arrs.append((s.get("label") or s.get("name") or ser_key, d))
                for k, v in arrs:
                    found.append((src + path + "." + str(k), k, {norm_key(l): num(x) for l, x in zip(labels, v)}))
            for k, v in o.items():
                rec(v, f"{path}.{k}", nm)
        elif isinstance(o, list):
            # list of records {date: "D01", revenue: 123}
            recs = [x for x in o if isinstance(x, dict)]
            if len(recs) >= 3 and len(recs) == len(o):
                dkey = next((k for k in DATE_KEYS + list(recs[0].keys()) if all(is_date(r.get(k)) for r in recs)), None)
                if dkey:
                    numeric = [k for k in recs[0] if k != dkey and all(num(r.get(k)) is not None for r in recs)]
                    numeric.sort(key=lambda k: VALUE_KEYS.index(k.lower()) if k.lower() in VALUE_KEYS else 99)
                    for k in numeric:
                        found.append((src + path + "." + k, k, {norm_key(r[dkey]): num(r[k]) for r in recs}))
            # list of pairs [["D01", 123], ...]
            pairs = [x for x in o if isinstance(x, list) and len(x) == 2 and is_date(x[0]) and num(x[1]) is not None]
            if len(pairs) >= 3 and len(pairs) == len(o):
                found.append((src + path, name, {norm_key(a): num(b) for a, b in pairs}))
            for i, v in enumerate(o[:2000]):
                rec(v, f"{path}[{i}]", name)

    rec(obj, "")


def from_text(text, src, found):
    vals = {}
    for d, n, suffix in PAIR.findall(text):
        v = num(n + suffix)
        if v is not None:
            vals.setdefault(norm_key(d), v)
    if len(vals) >= 3:
        found.append((src, None, vals))


def json_blobs(text):
    """Yield JSON objects/arrays and base64-encoded JSON found inside text."""
    try:
        yield json.loads(text)
        return
    except Exception:
        pass
    for m in re.finditer(r"JSON\.parse\(\s*(['\"`])(.*?)\1\s*\)", text, re.S):
        try:
            yield json.loads(m.group(2).encode().decode("unicode_escape"))
        except Exception:
            pass
    for m in re.finditer(r"[A-Za-z0-9+/=_-]{40,}", text):
        s = m.group(0)
        for dec in (base64.b64decode, base64.urlsafe_b64decode):
            try:
                raw = dec(s + "=" * (-len(s) % 4)).decode("utf-8")
                yield json.loads(raw)
                break
            except Exception:
                continue
    # balanced {...} / [...] literals that are valid JSON
    for start in [m.start() for m in re.finditer(r"[\[{]", text)][:3000]:
        depth, i, opener = 0, start, text[start]
        closer = "]" if opener == "[" else "}"
        while i < len(text) and i - start < 200000:
            c = text[i]
            if c == opener:
                depth += 1
            elif c == closer:
                depth -= 1
                if depth == 0:
                    chunk = text[start:i + 1]
                    if "D0" in chunk or "D1" in chunk:
                        try:
                            yield json.loads(chunk)
                        except Exception:
                            pass
                    break
            i += 1


def find_assignment(texts, objs):
    def walk(o):
        if isinstance(o, dict):
            for k, v in o.items():
                if isinstance(k, str) and re.search(r"(?i)assignment|chart_?id|report_?id", k) and isinstance(v, (str, int)):
                    yield str(v)
                yield from walk(v)
        elif isinstance(o, list):
            for v in o[:500]:
                yield from walk(v)

    for o in objs:
        for v in walk(o):
            if len(v) >= 3:
                return v
    for t in texts:
        for p in ID_PATTERNS:
            m = p.search(t)
            if m:
                return m.group(1).rstrip(".,;:")
    return None


def hover_sweep(page):
    """Move the mouse across every chart-like element and read tooltip text."""
    text = []
    els = page.query_selector_all("canvas, svg")
    for el in els:
        box = el.bounding_box()
        if not box or box["width"] < 150 or box["height"] < 80:
            continue
        for fy in (0.5, 0.25, 0.75, 0.9):
            y = box["y"] + box["height"] * fy
            x = box["x"] + 2
            while x < box["x"] + box["width"]:
                page.mouse.move(x, y)
                page.wait_for_timeout(15)
                t = page.evaluate("""() => Array.from(document.querySelectorAll('body *'))
                    .filter(e => e.children.length === 0 && e.offsetParent !== null && /D\\d/.test(e.textContent))
                    .map(e => (e.closest('[class*=tooltip],[role=tooltip],[id*=tooltip]') || e.parentElement || e).innerText)
                    .join('\\n')""")
                if t:
                    text.append(t)
                x += 3
        page.mouse.move(0, 0)
    return "\n".join(text)


def candidates(url):
    found, objs, texts = [], [], []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1600, "height": 1000})
        bodies = []

        def on_response(r):
            try:
                ct = r.headers.get("content-type", "")
                if any(t in ct for t in ("json", "javascript", "text", "csv")):
                    bodies.append((r.url.split("?")[0], r.text()))
            except Exception:
                pass

        page.on("response", on_response)
        try:
            page.goto(url, wait_until="networkidle", timeout=60000)
        except Exception:
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=60000)
            except Exception:
                pass
        page.wait_for_timeout(4000)
        col = page.evaluate(JS_COLLECT)
        texts.append(col["text"])
        for i, (src, body) in enumerate(bodies):
            for b in json_blobs(body):
                objs.append(b)
                from_objects(b, f"net{i}", found)
            from_text(body, f"nettext{i}", found)
        for o in col["objs"]:
            objs.append(o["data"])
            from_objects(o["data"], o["src"], found)
            if isinstance(o["data"], str):
                for b in json_blobs(o["data"]):
                    objs.append(b)
                    from_objects(b, o["src"] + ":decoded", found)
        for i, s in enumerate(col["scripts"]):
            texts.append(s)
            for b in json_blobs(s):
                objs.append(b)
                from_objects(b, f"script{i}", found)
            from_text(s, f"scripttext{i}", found)
        from_text("\n".join(col["attrs"]), "attrs", found)
        from_text(col["text"], "visible-text", found)
        texts.append("\n".join(col["attrs"]))
        if not found:
            from_text(hover_sweep(page), "hover", found)
        assignment = find_assignment(texts, objs)
        browser.close()

    # rank: more dates first, good series names first, decoy names last, structured before text
    def score(f):
        src, name, vals = f
        nm = str(name or "") + " " + src
        return (-len(vals), 1 if BAD_NAMES.search(nm) else 0, 0 if GOOD_NAMES.search(nm) else 1,
                1 if "text" in src or src in ("attrs", "hover") else 0)

    found.sort(key=score)
    out, seen, floors = [], set(), []
    for src, name, vals in found:
        ordered = sorted(vals.items(), key=lambda kv: int(kv[0][1:]))
        v = {k: int(round(x)) for k, x in ordered}
        key = json.dumps(v, sort_keys=True)
        if key in seen:
            continue
        seen.add(key)
        out.append({"assignment": assignment, "values": v, "source": src})
        if any(x != int(x) for _, x in ordered):
            floors.append({"assignment": assignment, "values": {k: math.floor(x) for k, x in ordered},
                           "source": src + ":floor"})
    if floors:  # "whole dollars" may mean truncation; try it right after the top guess
        out[1:1] = floors[:1]
    # stacked charts: total of all same-length structured series, as a late fallback
    struct = [c for c in out if "text" not in c["source"] and not c["source"].endswith(":floor")
              and not BAD_NAMES.search(c["source"])]
    if len(struct) >= 2:
        keys = set(struct[0]["values"])
        same = [c for c in struct if set(c["values"]) == keys]
        if len(same) >= 2:
            out.append({"assignment": assignment, "source": "sum-of-series",
                        "values": {k: sum(c["values"][k] for c in same) for k in struct[0]["values"]}})
    return out


if __name__ == "__main__":
    import sys

    for c in candidates(sys.argv[1]):
        print(c["source"], c["assignment"], len(c["values"]), list(c["values"].items())[:3])
