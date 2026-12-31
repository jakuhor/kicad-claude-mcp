"""Open a project page from disk in a headless browser and check it.

Usage: check_page.py <page folder> <screenshot folder>

Two widths, light and dark. Fails on a script error, an empty section or
sideways overflow. Standard library only; the page folder is not changed.
"""

import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

WIDTHS = {"desktop": 1200, "phone": 390}
HEIGHT = 5000                       # tall enough to show the whole page on one screenshot

# A missing viewer/ file is no error by itself: its section was not exported, or ends up empty.
ERRORS = """<script>window.__errors=[];
addEventListener("error",e=>{const u=e.target.src||e.target.href||"";
  if(e.message||!u.includes("/viewer/"))__errors.push(e.message||"cannot load "+u)},true);
addEventListener("unhandledrejection",e=>__errors.push(String(e.reason)));</script>"""

# The starter page's viewers set data-ready; other sections only have to show something.
CHECK = """<script>(async()=>{
const shown=()=>[...document.querySelectorAll("section")].filter(s=>!s.hidden);
const state=s=>{const v=s.querySelector(".view,#bom");
  if(v?.querySelector("iframe"))return "not checked (PDF viewer)";
  if(v&&["sch","pcb","b3d","bom"].includes(v.id))return v.dataset.ready?"ok":"empty: "+v.textContent.trim().slice(0,120);
  const body=[...s.querySelectorAll("*")].filter(e=>!e.closest("h1,h2,h3")&&!e.querySelector("h1,h2,h3"));
  return body.some(e=>e.getBoundingClientRect().height>0&&(e.textContent.trim()||e.matches("svg,canvas,img")))?"ok":"empty"};
const all=()=>Object.fromEntries(shown().map((s,i)=>[s.id||"section "+(i+1),state(s)]));
for(let i=0;i<300&&Object.values(all()).some(x=>x.startsWith("empty"));i++)await new Promise(r=>setTimeout(r,100));
const d=document.documentElement;
parent.postMessage({errors:__errors,sections:all(),overflow:d.scrollWidth-d.clientWidth},"*")})()</script>"""

# In a frame, because a headless window cannot be narrower than about 500 px.
FRAME = """<!DOCTYPE html><body style="margin:0"><iframe src="page.html" style="border:0;width:%dpx;height:%dpx"></iframe>
<script>addEventListener("message",e=>{const p=document.createElement("pre");p.id="RESULT";p.hidden=true;
p.textContent=JSON.stringify(e.data);document.body.append(p)})</script>"""


def find_browser() -> str | None:
    for name in ("msedge", "google-chrome", "chromium", "chromium-browser", "chrome", "microsoft-edge"):
        if found := shutil.which(name):
            return found
    places = [Path(os.environ[v]) / p for v in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA") if v in os.environ
              for p in ("Microsoft/Edge/Application/msedge.exe", "Google/Chrome/Application/chrome.exe")]
    places += [Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
               Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge")]
    return next((str(p) for p in places if p.is_file()), None)


def check(browser: str, page: Path, shots: Path, size: str, theme: str) -> tuple[str, dict]:
    name = f"{size}-{theme}"
    text = (page / "index.html").read_text(encoding="utf-8")
    text = re.sub(r"<html\b", f'<html data-theme="{theme}"', text, count=1)
    text = re.sub(r"<head>", lambda _: f'<head><base href="{page.as_uri()}/">{ERRORS}', text, count=1)
    head, end, tail = text.rpartition("</body>")
    text = head + CHECK + end + tail if end else text + CHECK
    # The browser may hold its profile for a moment after it ends.
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        (Path(tmp) / "page.html").write_text(text, encoding="utf-8")
        frame = Path(tmp) / "frame.html"
        frame.write_text(FRAME % (WIDTHS[size], HEIGHT), encoding="utf-8")
        shot = shots / f"{name}.png"
        try:
            run = subprocess.run(
                [browser, "--headless=new", "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--no-first-run",
                 "--hide-scrollbars", f"--user-data-dir={tmp}/profile", f"--window-size={max(WIDTHS[size], 500)},{HEIGHT}",
                 "--virtual-time-budget=40000", "--dump-dom", f"--screenshot={shot}", frame.as_uri()],
                stdin=subprocess.DEVNULL, capture_output=True, timeout=120)
        except subprocess.TimeoutExpired:
            return name, {"failed": "the browser did not finish in 120 s"}
    found = re.search(r'<pre id="RESULT"[^>]*>(.*?)</pre>', run.stdout.decode("utf-8", "replace"), re.S)
    if not found:
        return name, {"failed": "the page gave no result"}
    return name, {**json.loads(html.unescape(found[1])), "screenshot": str(shot)}


def main() -> int:
    if len(sys.argv) != 3:
        print(__doc__)
        return 2
    page, shots = (Path(a).resolve() for a in sys.argv[1:])
    if not (page / "index.html").is_file():
        print(f"no index.html in {page}")
        return 2
    browser = find_browser()
    if not browser:
        print("no Edge or Chrome found: the page was not checked")
        return 2
    shots.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(2) as pool:
        results = dict(pool.map(lambda job: check(browser, page, shots, *job),
                                [(s, t) for s in WIDTHS for t in ("light", "dark")]))
    bad = [n for n, r in results.items() if "failed" in r or r["errors"] or r["overflow"] > 0
           or any(v.startswith("empty") for v in r["sections"].values())]
    print(json.dumps({"passed": not bad, "failed": bad, "results": results}, indent=1))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
