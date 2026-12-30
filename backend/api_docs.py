"""Self-contained API reference for paying customers.

`main.py` runs the app with `docs_url=None, redoc_url=None, openapi_url=None`,
so the endpoint map is not public. That is the right default for a product whose
only moat is the risk data — but it also meant a customer paying $199/month got
a key and no contract: no paths, no parameters, no response shapes.

This module renders the schema that FastAPI already builds into a static HTML
page, served **behind the API key**. No CDN, no Swagger bundle: the page has to
work from a locked-down corporate network, and a docs page that pulls script
from a third party is a supply-chain surface we do not need.

Everything here is a pure function of the schema, so it is testable without a
server.
"""
from __future__ import annotations

import html
from typing import Any, Optional

HTTP_METHODS = ("get", "post", "put", "patch", "delete")

_METHOD_COLORS = {
    "get": "#0b7285",
    "post": "#2b8a3e",
    "put": "#e67700",
    "patch": "#5f3dc4",
    "delete": "#c92a2a",
}

_CSS = """
:root { color-scheme: light; }
* { box-sizing: border-box; }
body { margin: 0; padding: 32px 20px 80px; font: 14px/1.5 -apple-system,
       BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
       color: #101828; background: #f7f8fa; }
main { max-width: 980px; margin: 0 auto; }
h1 { font-size: 22px; margin: 0 0 4px; }
.sub { color: #667085; margin: 0 0 24px; font-size: 13px; }
h2 { font-size: 13px; text-transform: uppercase; letter-spacing: .06em;
     color: #475467; margin: 28px 0 10px; }
details { background: #fff; border: 1px solid #e4e7ec; border-radius: 8px;
          margin-bottom: 10px; overflow: hidden; }
summary { cursor: pointer; padding: 12px 14px; display: flex; gap: 10px;
          align-items: baseline; list-style: none; }
summary::-webkit-details-marker { display: none; }
.method { font-weight: 700; font-size: 11px; color: #fff; border-radius: 4px;
          padding: 2px 7px; text-transform: uppercase; letter-spacing: .04em;
          flex: none; }
.path { font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
        font-size: 13px; }
.summary-text { color: #667085; font-size: 12.5px; }
.body { padding: 0 14px 14px; border-top: 1px solid #f2f4f7; }
.body p { margin: 10px 0; color: #344054; }
table { width: 100%; border-collapse: collapse; margin: 8px 0 12px; font-size: 12.5px; }
th, td { text-align: left; padding: 5px 8px; border-bottom: 1px solid #f2f4f7;
         vertical-align: top; }
th { color: #667085; font-weight: 600; font-size: 11px; text-transform: uppercase;
     letter-spacing: .04em; }
code { font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
       background: #f2f4f7; padding: 1px 4px; border-radius: 3px; font-size: 12px; }
pre { background: #101828; color: #e4e7ec; padding: 12px; border-radius: 6px;
      overflow-x: auto; font-size: 12px; }
.req { color: #c92a2a; font-weight: 600; font-size: 11px; }
.note { background: #fffaeb; border: 1px solid #fedf89; border-radius: 8px;
        padding: 12px 14px; font-size: 13px; color: #57330a; margin-bottom: 20px; }
input { font: inherit; padding: 8px 10px; border: 1px solid #d0d5dd; border-radius: 6px;
        width: 320px; max-width: 100%; }
button { font: inherit; padding: 8px 14px; border-radius: 6px; border: 1px solid #1d4ed8;
         background: #1d4ed8; color: #fff; cursor: pointer; }
.keybar { display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 8px; }
.status { font-size: 12.5px; color: #667085; min-height: 18px; }
"""

_SCRIPT = """
(function () {
  var keyInput = document.getElementById('key');
  var status = document.getElementById('status');
  var content = document.getElementById('content');
  var shell = document.getElementById('shell');
  var saved = sessionStorage.getItem('amlg_key');
  if (saved) { keyInput.value = saved; }

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c];
    });
  }

  function methodBadge(m) {
    var colors = {get: '#0b7285', post: '#2b8a3e', put: '#e67700',
                  patch: '#5f3dc4', delete: '#c92a2a'};
    return '<span class="method" style="background:' + (colors[m] || '#475467') + '">' +
           esc(m) + '</span>';
  }

  function render(spec) {
    var groups = {};
    var paths = spec.paths || {};
    Object.keys(paths).sort().forEach(function (path) {
      var item = paths[path] || {};
      Object.keys(item).forEach(function (method) {
        if (['get', 'post', 'put', 'patch', 'delete'].indexOf(method) < 0) return;
        var op = item[method] || {};
        var tag = (op.tags && op.tags[0]) || 'default';
        (groups[tag] = groups[tag] || []).push({path: path, method: method, op: op});
      });
    });

    var out = '';
    Object.keys(groups).sort().forEach(function (tag) {
      out += '<h2>' + esc(tag) + '</h2>';
      groups[tag].forEach(function (entry) {
        var op = entry.op;
        out += '<details><summary>' + methodBadge(entry.method) +
               '<span class="path">' + esc(entry.path) + '</span>' +
               '<span class="summary-text">' + esc(op.summary || '') + '</span></summary>' +
               '<div class="body">';
        if (op.description) out += '<p>' + esc(op.description) + '</p>';
        var params = op.parameters || [];
        if (params.length) {
          out += '<table><tr><th>Parameter</th><th>In</th><th>Type</th><th></th></tr>';
          params.forEach(function (p) {
            out += '<tr><td><code>' + esc(p.name) + '</code></td><td>' + esc(p.in) +
                   '</td><td>' + esc((p.schema && p.schema.type) || '') + '</td><td>' +
                   (p.required ? '<span class="req">required</span>' : '') + '</td></tr>';
          });
          out += '</table>';
        }
        var body = op.requestBody;
        if (body) {
          out += '<p><span class="req">Body</span> ' + esc(body.description || '') + '</p>';
          out += '<pre>' + esc(JSON.stringify(body.content || {}, null, 2)) + '</pre>';
        }
        var responses = op.responses || {};
        out += '<table><tr><th>Status</th><th>Description</th></tr>';
        Object.keys(responses).sort().forEach(function (code) {
          out += '<tr><td><code>' + esc(code) + '</code></td><td>' +
                 esc((responses[code] || {}).description || '') + '</td></tr>';
        });
        out += '</table>';
        out += '<pre>curl -H "X-API-Key: YOUR_KEY" ' +
               esc(window.location.origin) + esc(entry.path) + '</pre>';
        out += '</div></details>';
      });
    });
    return out || '<p class="status">The schema is empty.</p>';
  }

  function load() {
    var key = keyInput.value.trim();
    if (!key) { status.textContent = 'Enter your API key first.'; return; }
    status.textContent = 'Loading…';
    fetch('/api/v1/openapi.json', {headers: {'X-API-Key': key}})
      .then(function (r) {
        if (r.status === 401) throw new Error('Key rejected (401).');
        if (r.status === 402) throw new Error('Monthly quota exceeded (402).');
        if (!r.ok) throw new Error('Request failed: ' + r.status);
        return r.json();
      })
      .then(function (spec) {
        sessionStorage.setItem('amlg_key', key);
        content.innerHTML = render(spec);
        shell.style.display = 'none';
        status.textContent = '';
      })
      .catch(function (e) { status.textContent = e.message; });
  }

  document.getElementById('load').addEventListener('click', load);
  keyInput.addEventListener('keydown', function (e) { if (e.key === 'Enter') load(); });
  try { load(); } catch (e) { /* no saved key */ }
})();
"""


def _resolve(spec: dict, schema: Optional[dict]) -> dict:
    """Follow one level of `$ref` so parameter types are readable."""
    if not isinstance(schema, dict):
        return {}
    ref = schema.get("$ref")
    if not isinstance(ref, str) or not ref.startswith("#/"):
        return schema
    node: Any = spec
    for part in ref.lstrip("#/").split("/"):
        if not isinstance(node, dict):
            return {}
        node = node.get(part)
    return node if isinstance(node, dict) else {}


def _param_kind(spec: dict, param: dict) -> str:
    schema = _resolve(spec, param.get("schema") or {})
    kind = schema.get("type")
    if not kind and schema.get("anyOf"):
        kinds = [(_resolve(spec, part) or {}).get("type") for part in schema["anyOf"]]
        kind = "/".join([k for k in kinds if k and k != "null"]) or "any"
    return str(kind or "")


def render_docs_html(spec: dict, title: str = "AML Guard API", version: str = "") -> str:
    """Static page for the schema.

    Rendered server-side on purpose: the endpoint list, parameters and response
    codes are in the HTML, so the page is useful even with JavaScript disabled
    (the key form and the interactive schema need JS, the contract does not).
    """
    spec = spec or {}
    paths = spec.get("paths") or {}
    info = spec.get("info") or {}
    version = version or str(info.get("version") or "")

    groups: dict[str, list] = {}
    for path in sorted(paths):
        item = paths[path] or {}
        if not isinstance(item, dict):
            continue
        for method in HTTP_METHODS:
            op = item.get(method)
            if not isinstance(op, dict):
                continue
            tags = op.get("tags") or ["default"]
            groups.setdefault(str(tags[0]), []).append((method, path, op))

    body: list[str] = [
        "<main>",
        f"<h1>{html.escape(title)}</h1>",
        f'<p class="sub">Version {html.escape(version or "n/a")} · schema available only with a valid'
        " <code>X-API-Key</code>.</p>",
        '<div class="note">Your key is used for this page only: it is sent as an'
        " <code>X-API-Key</code> header, kept in this browser tab's session storage,"
        " and never placed in a URL or a log.</div>",
        '<div id="shell">',
        '<div class="keybar">',
        '<input id="key" type="password" autocomplete="off" placeholder="X-API-Key">',
        '<button id="load" type="button">Load schema</button>',
        "</div>",
        '<p id="status" class="status">Without a key you can read the endpoint'
        " list below; the request/response shapes are loaded with your key.</p>",
        "</div>",
    ]

    for tag in sorted(groups):
        body.append(f"<h2>{html.escape(tag)}</h2>")
        for method, path, op in groups[tag]:
            color = _METHOD_COLORS.get(method, "#475467")
            summary = html.escape(str(op.get("summary") or ""))
            body.append("<details>")
            body.append(
                "<summary>"
                f'<span class="method" style="background:{color}">{method.upper()}</span>'
                f'<span class="path">{html.escape(path)}</span>'
                f'<span class="summary-text">{summary}</span>'
                "</summary>"
            )
            body.append('<div class="body">')
            description = op.get("description")
            if description:
                body.append(f"<p>{html.escape(str(description))}</p>")

            params = [p for p in (op.get("parameters") or []) if isinstance(p, dict)]
            if params:
                body.append(
                    "<table><tr><th>Parameter</th><th>In</th><th>Type</th><th></th></tr>"
                )
                required_mark = '<span class="req">required</span>'
                for param in params:
                    flag = required_mark if param.get("required") else ""
                    body.append(
                        "<tr>"
                        f'<td><code>{html.escape(str(param.get("name") or ""))}</code></td>'
                        f'<td>{html.escape(str(param.get("in") or ""))}</td>'
                        f'<td>{html.escape(_param_kind(spec, param))}</td>'
                        f"<td>{flag}</td>"
                        "</tr>"
                    )
                body.append("</table>")

            responses = op.get("responses") or {}
            if isinstance(responses, dict) and responses:
                body.append("<table><tr><th>Status</th><th>Description</th></tr>")
                for code in sorted(responses, key=str):
                    desc = (responses[code] or {}).get("description") or ""
                    body.append(
                        f"<tr><td><code>{html.escape(str(code))}</code></td>"
                        f"<td>{html.escape(str(desc))}</td></tr>"
                    )
                body.append("</table>")

            body.append(
                '<pre>curl -H "X-API-Key: YOUR_KEY" '
                f"https://your-host{html.escape(path)}</pre>"
            )
            body.append("</div></details>")

    if not groups:
        body.append('<p class="status">The schema is empty.</p>')

    body.append('<h2>Pricing</h2>')
    body.append(
        '<p class="sub">API Starter — $49/month, 500 checks. API Pro — $199/month,'
        " 3,000 checks. Quota is per calendar month, rolled over every 30 days;"
        " an exhausted key gets HTTP 402 until the window resets.</p>"
    )
    body.append("</main>")

    return (
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="robots" content="noindex,nofollow">'
        f"<title>{html.escape(title)}</title><style>{_CSS}</style></head><body>"
        + "".join(body)
        + f"<script>{_SCRIPT}</script></body></html>"
    )
