"""Batch 4 UI cleanup & deduplication tests (items 4.3-ui & 4.5-ui).

Verifies:
- 4.3-ui: mock-provider.js archived under _archive/dashboard/js/data/mock-provider.js,
  removed from index.html, and MockProvider fallbacks removed from data-service.js.
- 4.5-ui: local escHtml/apiBase port-detection helpers deduplicated onto dashboard/js/utils.js,
  and dashboard/css/pro.css duplicate/overridden rules consolidated with identical cascade.
"""
from __future__ import annotations

import json
import pathlib
import re
import subprocess

ROOT = pathlib.Path(__file__).resolve().parents[2]
DASH = ROOT / "dashboard"


def _run_node(script: str) -> dict:
    proc = subprocess.run(
        ["node", "-"],
        input=script,
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"Node exited {proc.returncode}:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    lines = [l for l in proc.stdout.strip().splitlines() if l.strip()]
    return json.loads(lines[-1])


def _parse_top_level_css(path: pathlib.Path) -> list[tuple[str, dict[str, str]]]:
    txt = re.sub(r"/\*.*?\*/", "", path.read_text(encoding="utf-8"), flags=re.S)
    out: list[tuple[str, dict[str, str]]] = []
    depth = 0
    buf: list[str] = []
    sel = ""
    for ch in txt:
        if ch == "{":
            if depth == 0:
                sel = " ".join("".join(buf).split())
                buf = []
            else:
                buf.append(ch)
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                if sel and not sel.startswith("@"):
                    props: dict[str, str] = {}
                    for item in "".join(buf).split(";"):
                        if ":" in item:
                            k, v = item.split(":", 1)
                            props[k.strip().lower()] = " ".join(v.split())
                    out.append((sel, props))
                buf = []
                sel = ""
            else:
                buf.append(ch)
        else:
            buf.append(ch)
    return out


def _effective_cascade(paths: list[pathlib.Path]) -> dict[str, dict[str, str]]:
    cascade: dict[str, dict[str, str]] = {}
    for p in paths:
        for sel, props in _parse_top_level_css(p):
            for single in (x.strip() for x in sel.split(",") if x.strip()):
                cascade.setdefault(single, {}).update(props)
    return cascade


def test_4_3_mock_provider_archived_and_unreferenced():
    live_mock = DASH / "js" / "data" / "mock-provider.js"
    archived_mock = ROOT / "_archive" / "dashboard" / "js" / "data" / "mock-provider.js"
    assert not live_mock.exists(), f"{live_mock} must be archived"
    if not (ROOT / ".git").is_file() or (ROOT / "_archive").is_dir():
        assert archived_mock.exists(), f"{archived_mock} missing"

    index_html = (DASH / "index.html").read_text(encoding="utf-8")
    assert "mock-provider.js" not in index_html, "index.html still loads mock-provider.js"
    assert "Mock Data Mode" not in index_html, "index.html still shows static Mock Data Mode banner"

    for js_file in (DASH / "js").rglob("*.js"):
        txt = js_file.read_text(encoding="utf-8")
        assert "MockProvider" not in txt, f"{js_file} still references MockProvider"
        assert "mock-provider" not in txt, f"{js_file} still references mock-provider"

    # Even if CRAVE_DATA_MODE='mock' is set in globals, DataService uses ApiProvider & reports non-mock
    res = _run_node("""
const fs = require('fs');
const vm = require('vm');
const ctx = {
  console: { log: () => {}, warn: () => {}, error: () => {} },
  CRAVE_DATA_MODE: 'mock',
  ApiProvider: { name: 'api', getPropFirms: () => ({ firms: [] }), getStreamUrl: () => '/api/stream' },
};
ctx.window = ctx;
vm.runInNewContext(fs.readFileSync('dashboard/js/utils.js', 'utf8'), ctx);
vm.runInNewContext(fs.readFileSync('dashboard/js/data/data-service.js', 'utf8'), ctx);
ctx.DS.init();
console.log(JSON.stringify({
  mode: ctx.DS._mode,
  provider: ctx.DS._provider && ctx.DS._provider.name,
  isMock: ctx.DS.isMock(),
  isLive: ctx.DS.isLive(),
}));
""")
    assert res == {"mode": "api", "provider": "api", "isMock": False, "isLive": True}, res


def test_4_5_utils_single_source_of_truth_and_deduplicated_helpers():
    # Multi-port 9090/5500/3000/8080 dev-server base detection should live ONLY in js/utils.js
    for rel in [
        "dashboard/js/account-selector.js",
        "dashboard/js/data/api-provider.js",
        "dashboard/js/pages/backtest-page.js",
        "dashboard/js/pages/prop-eval-page.js",
        "dashboard/js/data/data-service.js",
    ]:
        txt = (ROOT / rel).read_text(encoding="utf-8")
        assert "port === 9090" not in txt, f"{rel} still duplicates dev-server port list from utils.js"

    index_html = (DASH / "index.html").read_text(encoding="utf-8")
    assert "streamUrl: `${window.CRAVE_API_BASE || ''}/api/stream`" not in index_html, (
        "index.html ConnMgr.init should use _apiUrl('/api/stream')"
    )

    # Load utils.js + data/page modules together in Node vm and verify delegation
    res = _run_node("""
const fs = require('fs');
const vm = require('vm');
const calls = [];
const ctx = {
  console: { log: () => {}, warn: () => {}, error: () => {} },
  location: { protocol: 'http:', hostname: '127.0.0.1', port: '9090' },
  CRAVE_API_TOKEN: 'secret-tok',
  AbortSignal: { timeout: () => undefined },
  fetch: async (url, opts) => { calls.push({ url, opts }); return { ok: true, json: async () => ({ accounts: [] }) }; },
  document: { addEventListener: () => {}, getElementById: () => null },
  setInterval: () => 1,
  CustomEvent: function(n, o) { this.name = n; this.detail = o && o.detail; },
  dispatchEvent: () => {},
};
ctx.window = ctx;
ctx.window.addEventListener = () => {};
vm.runInNewContext(fs.readFileSync('dashboard/js/utils.js', 'utf8'), ctx);
vm.runInNewContext(fs.readFileSync('dashboard/js/data/api-provider.js', 'utf8'), ctx);
vm.runInNewContext(fs.readFileSync('dashboard/js/data/data-service.js', 'utf8'), ctx);
vm.runInNewContext(fs.readFileSync('dashboard/js/account-selector.js', 'utf8'), ctx);
ctx.DS.init();

Promise.resolve(ctx.ApiProvider.getStrategyDetail('a/b')).then(() => {
  console.log(JSON.stringify({
    apiBase: ctx.apiBase(),
    providerBase: ctx.ApiProvider.BASE_URL,
    streamUrl: ctx.DS.getStreamUrl(),
    escaped: ctx.escHtml(`<x "'&>`),
    regime: ctx.DS.fmt.regime(`<img src="x">`),
    fetchUrl: calls[0] && calls[0].url,
    tokenHeader: calls[0] && calls[0].opts && calls[0].opts.headers && calls[0].opts.headers['X-CRAVE-Token'],
  }));
});
""")
    assert res["apiBase"] == "http://127.0.0.1:8765", res
    assert res["providerBase"] == "http://127.0.0.1:8765", res
    assert res["streamUrl"] == "http://127.0.0.1:8765/api/stream", res
    assert res["escaped"] == "&lt;x &quot;&#39;&amp;&gt;", res
    assert "<img" not in res["regime"], res
    assert res["fetchUrl"] == "http://127.0.0.1:8765/api/strategies/a%2Fb/detail", res
    assert res["tokenHeader"] == "secret-tok", res


def test_4_5_pro_css_no_duplicate_crave_modal_or_redundant_internal_rules():
    pro_path = DASH / "css" / "pro.css"
    pro_rules = _parse_top_level_css(pro_path)

    seen: dict[str, int] = {}
    for sel, _props in pro_rules:
        seen[sel] = seen.get(sel, 0) + 1
    dups = {s: n for s, n in seen.items() if n > 1}
    assert not dups, f"pro.css still has internal duplicate selectors: {dups}"

    # .crave-modal must be single-rule without !important workarounds
    modal_rules = [props for sel, props in pro_rules if sel == ".crave-modal"]
    assert len(modal_rules) == 1, modal_rules
    for prop, val in modal_rules[0].items():
        assert "!important" not in val, f".crave-modal.{prop} still uses !important: {val}"

    # Exact no-op rules duplicating base/layout/components should be gone from pro.css
    pro_sels = {sel for sel, _ in pro_rules}
    for noop in (".data-table", ".time-pills", ".health-metric:last-child"):
        assert noop not in pro_sels, f"pro.css still carries identical no-op rule {noop}"

    # Effective cascade across all 5 stylesheets must remain unchanged (modulo dropped !important)
    cascade = _effective_cascade([
        DASH / "css" / "base.css",
        DASH / "css" / "layout.css",
        DASH / "css" / "components.css",
        DASH / "css" / "backtest.css",
        pro_path,
    ])
    assert cascade[".crave-modal"]["max-width"] == "720px"
    assert cascade[".crave-modal"]["border-radius"] == "14px"
    assert "linear-gradient(165deg" in cascade[".crave-modal"]["background"]
    assert cascade[".panel"]["overflow"] == "hidden"
    assert "linear-gradient(180deg" in cascade[".panel"]["background"]
    assert cascade[".panel-header"]["padding"] == "14px 18px"
    assert cascade[".panel-header"]["border-bottom"] == "1px solid rgba(255, 255, 255, 0.055)"
    assert cascade[".panel-title"]["font-size"] == "14.5px"
    assert cascade[".panel-title"]["font-weight"] == "650"
    assert cascade[".panel-subtitle"]["color"] == "#64748b"
    assert cascade[".kpi-card"]["padding"] == "18px 20px"
    assert cascade[".kpi-card:hover"]["transform"] == "none"
    assert cascade[".kpi-card:hover"]["border-color"] == "rgba(59, 130, 246, 0.28)"
    assert cascade["::-webkit-scrollbar"] == {"width": "7px", "height": "7px"}
    assert cascade["::-webkit-scrollbar-thumb"]["background"] == "rgba(148, 163, 184, 0.22)"
    assert cascade[".data-table"]["font-size"] == "12.5px"
    assert cascade[".time-pills"] == {"display": "flex", "gap": "4px"}
    assert cascade[".health-metric:last-child"] == {"border-bottom": "none"}


def test_4_5_dashboard_files_line_endings_and_bom_clean():
    paths = [
        DASH / "index.html",
        DASH / "js" / "data" / "api-provider.js",
        DASH / "js" / "data" / "data-service.js",
        DASH / "js" / "account-selector.js",
        DASH / "js" / "pages" / "backtest-page.js",
        DASH / "js" / "pages" / "prop-eval-page.js",
        DASH / "css" / "pro.css",
        DASH / "css" / "base.css",
        DASH / "js" / "utils.js",
        pathlib.Path(__file__),
    ]
    for path in paths:
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"BOM present in {path}"
        crlf = raw.count(b"\r\n")
        lf_only = raw.count(b"\n") - crlf
        assert (crlf == 0 or lf_only == 0) and (crlf + lf_only) > 0, (
            f"{path} has mixed line endings: crlf={crlf} lf_only={lf_only}"
        )


def test_ai_loading_bouncing_dots_present_and_escaped():
    base_css = (DASH / "css" / "base.css").read_text(encoding="utf-8")
    html = (DASH / "index.html").read_text(encoding="utf-8")
    assert "@keyframes ai-dot-bounce" in base_css and ".ai-dots" in base_css
    assert "@keyframes ai-dot-bounce" in html and ".ai-dots" in html
    assert "_aiDotsHtml('Converting & Verifying')" in html
    assert "_aiDotsHtml('Validating & Saving')" in html
    assert "_aiDotsHtml('Saving')" in html
    assert "<i data-lucide=\"loader-2\"" not in html

    m = re.search(r"function _aiDotsHtml\(label\)\s*\{.*?\n\}", html, re.S)
    assert m
    script = f"""
function _escHtml(s) {{ return String(s == null ? '' : s).replace(/[&<>"']/g, c => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[c])); }}
{m.group(0)}
console.log(JSON.stringify({{ out: _aiDotsHtml('<img src=x onerror=alert(1)>') }}));
"""
    res = _run_node(script)
    assert "ai-dots" in res["out"] and "<img" not in res["out"], res["out"]
