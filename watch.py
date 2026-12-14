"""Poll the GA6 night-chart question; on an open window extract, publish and submit.

Runs on GitHub Actions (or anywhere with Python + Playwright). Credentials come
only from environment variables (GitHub Actions secrets):

    GA6_EMAIL, GA6_QUIZSIGN

Nothing secret is printed: logs contain only counts, sources and the grader's
score. The chart URL (which embeds the quizSign) is never written to disk.
"""
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from extract import candidates

BASE = os.environ.get("GA6_BASE", "https://exam.sanand.workers.dev").rstrip("/")
EMAIL = (os.environ.get("GA6_EMAIL") or "").strip()
SIGN = (os.environ.get("GA6_QUIZSIGN") or "").strip()
if not EMAIL or not SIGN:
    sys.exit("GA6_EMAIL / GA6_QUIZSIGN secrets are not set")

QID = "q-night-chart-server"
RUN_SECONDS = int(os.environ.get("RUN_SECONDS", str(5 * 3600 + 20 * 60)))
POLL = int(os.environ.get("POLL_SECONDS", "30"))
REPO = os.environ.get("GITHUB_REPOSITORY", "25f2007285/tds-2026-ga6-chart")
QS = urllib.parse.urlencode({"email": EMAIL, "quizSign": SIGN, "questionId": QID})
CHART_URL = f"{BASE}/questionData?{QS}"

EXTRACT_HEADER = """\
Reproducible extraction - TDS 2026 Sep GA6, Q2 "The chart without a CSV"
=======================================================================

The chart is served by the exam at /questionData (signed with the student's
quizSign) and is only available during a short, unannounced window. Outside the
window the endpoint returns {"error":"No chart is currently available."}.

An always-on watcher (watch.py) polls GET /night-chart-status every 30 seconds.
When active, it opens the chart page in headless Chromium (extract.py), which
reads the exact values from the chart library, network responses, embedded JSON,
SVG/DOM attributes and tooltips. It writes report.json, commits it with
README.md and extract.txt, and submits the commit permalink to
POST /night-chart-submit. Candidates are retried until the grader returns full
marks. Credentials and the signed chart URL are never written to this repository.
"""


def log(*a):
    print(datetime.now(timezone.utc).strftime("%H:%M:%S"), *a, flush=True)


def http(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path,
        data=data,
        method=method,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "ga6-night-chart-watcher",
            "Cache-Control": "no-store",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except Exception:
            return e.code, {}


def status():
    return http("GET", "/night-chart-status?" + QS)[1]


def git(*args):
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout.strip()


def write_extract_txt(source):
    with open("extract.txt", "w", encoding="utf-8") as fh:
        fh.write(EXTRACT_HEADER)
        fh.write(f"\nSource used for this report: {source}\n\n")
        for name in ("extract.py", "watch.py"):
            try:
                with open(name, encoding="utf-8") as src:
                    fh.write("=" * 72 + f"\n{name}\n" + "=" * 72 + "\n" + src.read() + "\n")
            except OSError:
                pass


def publish(cand):
    report = {"assignment": cand["assignment"], "values": cand["values"]}
    with open("report.json", "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2, sort_keys=True)
        fh.write("\n")
    write_extract_txt(cand["source"])
    git("add", "report.json", "extract.txt", "README.md")
    changed = subprocess.run(["git", "status", "--porcelain"], capture_output=True, text=True).stdout.strip()
    if changed:
        git("commit", "-m", f"report: {len(cand['values'])} values from {cand['source'][:60]}")
    for _ in range(3):
        try:
            git("push", "origin", "HEAD:main")
            break
        except subprocess.CalledProcessError:
            try:
                git("pull", "--rebase", "origin", "main")
            except subprocess.CalledProcessError:
                pass
    sha = git("rev-parse", "HEAD")
    return f"https://github.com/{REPO}/blob/{sha}/report.json"


def submit(url):
    code, res = http("POST", "/night-chart-submit", {"email": EMAIL, "quizSign": SIGN, "url": url})
    if code != 200:
        log("submit error", code, res.get("error"))
    return res


def handle_window(st):
    log("CHART OPEN. deadline", st.get("deadline"))
    tried, best, attempts = set(), st.get("score", 0) or 0, 0
    while attempts < 12:
        s = status()
        if not s.get("active"):
            log("window closed")
            return best
        try:
            cands = candidates(CHART_URL)
        except Exception as e:
            log("extraction error:", type(e).__name__, str(e)[:200])
            time.sleep(10)
            attempts += 1
            continue
        log(f"{len(cands)} candidate(s):", [(c["source"][:50], len(c["values"]), bool(c["assignment"])) for c in cands[:10]])
        fresh = [c for c in cands if c["assignment"] and json.dumps(c, sort_keys=True) not in tried]
        if not fresh:
            log("no new candidate with an assignment id; retrying in 20s")
            time.sleep(20)
            attempts += 1
            continue
        for c in fresh[:6]:
            tried.add(json.dumps(c, sort_keys=True))
            attempts += 1
            url = publish(c)
            log("published", url.split("/blob/")[1][:12], "from", c["source"][:60])
            time.sleep(8)  # let GitHub serve the new commit
            res = submit(url)
            if res.get("error") and "not found" in str(res.get("error")).lower():
                time.sleep(20)
                res = submit(url)
            log(f"graded: {res.get('correct')}/{res.get('total')} exact, best mark {res.get('score')}")
            best = max(best, float(res.get("score") or 0))
            if best >= 1:
                return best
    return best


def main():
    start = time.time()
    log("watching; run budget", RUN_SECONDS, "s")
    while time.time() - start < RUN_SECONDS:
        try:
            st = status()
        except Exception as e:
            log("status error:", type(e).__name__)
            time.sleep(POLL)
            continue
        if (st.get("score") or 0) >= 1:
            log("already have full marks; nothing to do")
            return
        if st.get("active"):
            best = handle_window(st)
            log("window handled, best", best)
            if best >= 1:
                return
        time.sleep(POLL)
    log("run budget used up; the next scheduled run takes over")


if __name__ == "__main__":
    main()
