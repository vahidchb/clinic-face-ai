"""Build the standalone phone demo: ~/workspace/your_files/clinic-face-ai-demo.html

Inlines the real app (index.html + style.css + app.js + vendored jQuery)
plus the sample photo (base64) and a baked-in demo analysis, and stubs
$.ajax so /api/analyze renders the baked analysis and /api/simulate shows
an honest 'needs the server' message. No server, no gateway credit.

Usage: python3 scripts/build-demo-file.py
"""
import base64
import json
import os

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = "/home/hatch/workspace/your_files/clinic-face-ai-demo.html"

html = open(f"{BASE}/static/index.html").read()
css = open(f"{BASE}/static/style.css").read()
js = open(f"{BASE}/static/app.js").read()
jq = open(f"{BASE}/static/vendor/jquery.min.js").read()
img_b64 = base64.b64encode(open(f"{BASE}/static/sample.jpg", "rb").read()).decode()
analysis = json.load(open(f"{BASE}/test_output/v2_photo3_analysis.json"))
analysis["demo"] = True  # badge must say demo data, never "real analysis"

old_fetch = """function loadSamplePhoto() {
    fetch("/static/sample.jpg").then((r) => {
      if (!r.ok) throw new Error("sample not found");
      return r.blob();
    }).then((b) => {
      const reader = new FileReader();
      reader.onload = (e) => showPhoto(e.target.result);
      reader.readAsDataURL(b);
    }).catch(() => {
      // No sample (or no server): leave the empty placeholder and let the
      // doctor pick a photo — never a broken-image icon or a dead page.
      $("#uploadHint").text("یک عکس انتخاب کنید.");
    });
  }"""
assert old_fetch in js, "sample fetch block not found in app.js"
js = js.replace(old_fetch, "function loadSamplePhoto() { showPhoto(window.SAMPLE_DATA_URL); }")

html = html.replace(
    '<link rel="stylesheet" href="/static/style.css">',
    "<style>\n" + css + "\n</style>",
)
html = html.replace(
    '<script src="/static/vendor/jquery.min.js"></script>',
    "<script>\n" + jq + "\n</script>",
)
analysis_js = json.dumps(analysis, ensure_ascii=False).replace("</", "<\\/")
bridge = (
    '<script>\nwindow.SAMPLE_DATA_URL = "data:image/jpeg;base64,' + img_b64 + '";\n'
    "window.DEMO_ANALYSIS = " + analysis_js + ";\n"
    "(function(){ var _ajax = $.ajax; $.ajax = function (opts) {\n"
    '  if (opts.url === "/api/analyze") { setTimeout(function(){ opts.success && opts.success(window.DEMO_ANALYSIS); opts.complete && opts.complete(); }, 1500); return {abort:function(){}}; }\n'
    '  if (opts.url === "/api/simulate") { setTimeout(function(){ opts.success && opts.success({error:"not_ready", message:"در نسخه‌ی نمایشی روی گوشی، ساخت عکس واقعی نیاز به سرور دارد — روی کامپیوتر با run.bat اجرا می‌شود."}); opts.complete && opts.complete(); }, 800); return {abort:function(){}}; }\n'
    "  return _ajax.apply($, arguments); }; })();\n</script>"
)
html = html.replace(
    '<script src="/static/app.js"></script>', bridge + "\n<script>\n" + js + "\n</script>"
)
open(OUT, "w").write(html)
print("written", OUT, "bytes:", len(html))
