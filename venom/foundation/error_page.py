"""The pages people see when something goes wrong.

renderErrorPage() is the developer's page, shown while APP_DEBUG is on: the exception, the
likely problem and its fix, the stack with the source of every frame, and the request.

statusPage() is the visitor's page: a status code and a few words, the way Laravel shows
"500 | Server Error". It says nothing about what went wrong inside the application.

Both are whole documents with their own styles and no outside files, so they still work when
the application's assets, views or database are what failed.
"""

from __future__ import annotations

import html
import platform
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from venom.foundation.errors import Frame

_HIDDEN_HEADERS = {"cookie", "authorization", "proxy-authorization", "x-csrf-token", "x-xsrf-token", "x-api-key"}
_HIDDEN_FIELDS = ("password", "secret", "token", "key", "card", "cvv", "pin")

escape = html.escape


# The visitor's page ---------------------------------------------------------------------------------

# Outfit, from Google Fonts. Without a connection the page falls back to the system's own font.
_FONT = ('<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>'
         '<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Outfit:wght@300;400;500;600;700&display=swap">')

_STATUS_STYLES = """
*{box-sizing:border-box}html,body{height:100%}
body{margin:0;display:flex;align-items:center;justify-content:center;background:#f8fafc;color:#64748b;
font-family:Outfit,ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;-webkit-font-smoothing:antialiased}
main{display:flex;align-items:center;padding:24px;max-width:100%}
.code{padding:0 18px 0 0;font-size:20px;letter-spacing:.05em;color:#475569;border-right:1px solid #cbd5e1}
.words{padding:0 0 0 18px;font-size:16px;letter-spacing:.08em;text-transform:uppercase}
.detail{display:block;margin-top:6px;font-size:14px;letter-spacing:0;text-transform:none;color:#94a3b8;max-width:520px}
@media (prefers-color-scheme:dark){body{background:#0f172a;color:#94a3b8}.code{color:#cbd5e1;border-right-color:#334155}.detail{color:#64748b}}
"""


def statusPage(status: int, title: str, detail: str = "") -> str:
    """The plain page for an HTTP status: the code, a line, and the words that go with it."""
    extra = f'<span class="detail">{escape(detail)}</span>' if detail and detail != title else ""
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
            f"<title>{status} {escape(title)}</title>{_FONT}<style>{_STATUS_STYLES}</style></head>"
            f'<body><main><div class="code">{status}</div><div class="words">{escape(title)}{extra}</div></main></body></html>')


# The developer's page -------------------------------------------------------------------------------

def _versions() -> list[tuple[str, str]]:
    import venom

    return [("Python", platform.python_version()), ("Venom", getattr(venom, "__version__", ""))]


def _chain(error: BaseException) -> list[BaseException]:
    """The exceptions that led to this one, nearest first."""
    found: list[BaseException] = []
    current = error.__cause__ or (error.__context__ if not error.__suppress_context__ else None)
    while current is not None and current not in found and len(found) < 8:
        found.append(current)
        current = current.__cause__ or (current.__context__ if not current.__suppress_context__ else None)
    return found


def _requestRows(request: Any) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """(the query string's values, the headers), with secrets replaced by '(hidden)'."""
    query: list[tuple[str, str]] = []
    try:
        for key, value in dict(getattr(request, "query_params", None) or {}).items():
            hidden = any(word in str(key).lower() for word in _HIDDEN_FIELDS)
            query.append((str(key), "(hidden)" if hidden else str(value)))
    except Exception:  # noqa: BLE001  (the page must render whatever the request looks like)
        query = []
    headers = [(str(key), "(hidden)" if str(key).lower() in _HIDDEN_HEADERS else str(value))
               for key, value in (getattr(request, "headers", {}) or {}).items()]
    return query, headers


def _safeUrl(url: str) -> str:
    """The address with the values of secret-looking query fields replaced, as in the query table."""
    if "?" not in url:
        return url
    address, query = url.split("?", 1)
    pieces = []
    for piece in query.split("&"):
        key = piece.split("=", 1)[0]
        hidden = "=" in piece and any(word in key.lower() for word in _HIDDEN_FIELDS)
        pieces.append(f"{key}=(hidden)" if hidden else piece)
    return address + "?" + "&".join(pieces)


def _table(rows: list[tuple[str, str]], empty: str) -> str:
    if not rows:
        return f'<p class="none">{escape(empty)}</p>'
    body = "".join(f"<tr><th>{escape(key)}</th><td>{escape(value)}</td></tr>" for key, value in rows)
    return f"<table>{body}</table>"


def _codeBlock(frame: "Frame") -> str:
    if not frame.code:
        return '<p class="none">The source of this frame is not a file that can be shown.</p>'
    lines = "".join(
        f'<span class="{"current" if number == frame.line else "line"}"><span class="number">{number}</span>{escape(text) or " "}</span>'
        for number, text in frame.code)
    return f"<pre>{lines}</pre>"


def _markdown(error: BaseException, frames: "list[Frame]", solution: Any, method: str, url: str) -> str:
    """The error as Markdown, for pasting into an issue or a chat."""
    lines = [f"# {type(error).__name__}", "", str(error) or type(error).__name__, ""]
    if method or url:
        lines += [f"Request: {method} {url}".strip(), ""]
    lines += ["Versions: " + ", ".join(f"{name} {version}" for name, version in _versions()), ""]
    if solution is not None:
        lines += [f"Likely problem: {solution.title}", solution.explanation, f"How to fix it: {solution.solution}", ""]
    lines.append("## Stack")
    for frame in reversed(frames):
        mark = "" if frame.isApplication else " (framework)"
        lines.append(f"- {frame.file}:{frame.line} in {frame.function}(){mark}")
    for cause in _chain(error):
        lines += ["", f"Caused by {type(cause).__name__}: {cause}"]
    return "\n".join(lines)


def renderErrorPage(error: BaseException, request: Any = None) -> str:
    # Imported here: that module imports this one, and a status page needs none of it
    from venom.foundation.errors import Solutions, collectFrames, originOf

    solution = Solutions.find(error)
    frames = collectFrames(error)
    origin = originOf(frames)
    newestFirst = list(reversed(frames))
    opened = newestFirst.index(origin) if origin in newestFirst else 0
    kind, module = type(error).__qualname__, type(error).__module__
    message = str(error) or type(error).__name__
    method = str(getattr(request, "method", "") or "") if request is not None else ""
    url = _safeUrl(str(getattr(request, "url", "")) or getattr(request, "path", "")) if request is not None else ""
    title = message if len(message) <= 80 else message[:77] + "..."

    parts: list[str] = [
        f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{escape(kind)}: {escape(title)}</title>{_FONT}<style>{_STYLES}</style>"
        f"<script>{_THEME_SCRIPT}</script></head><body>",
        '<nav class="bar"><span class="brand">Venom</span>',
        "".join(f'<span class="version">{escape(name)} <b>{escape(version)}</b></span>' for name, version in _versions()),
        '<span class="space"></span><button type="button" data-copy>Copy as Markdown</button>'
        '<button type="button" data-theme aria-label="Switch light and dark">Light / dark</button></nav><main>',
    ]

    # What happened
    parts.append(f'<header class="card what"><p class="kind"><span class="module">{escape(module)}.</span>{escape(kind)}</p>'
                 f"<h1>{escape(message)}</h1><p class=\"meta\"><span class=\"badge status\">500</span>")
    if method:
        parts.append(f'<span class="badge method">{escape(method)}</span>')
    if url:
        parts.append(f'<code class="url">{escape(url)}</code>')
    parts.append("</p>")
    if origin is not None:
        parts.append(f'<p class="where">in <code>{escape(origin.file)}</code> at line <strong>{origin.line}</strong>, '
                     f"inside <code>{escape(origin.function)}()</code></p>")
    parts.append("</header>")

    # The likely problem
    if solution is not None:
        parts.append(f'<section class="card solution"><p class="label">Likely problem</p><h2>{escape(solution.title)}</h2>'
                     f"<p>{escape(solution.explanation)}</p>")
        if solution.solution:
            parts.append(f'<p class="fix"><strong>How to fix it:</strong> {escape(solution.solution)}</p>')
        if solution.command:
            parts.append(f'<pre class="command">{escape(solution.command)}</pre>')
        if solution.docsUrl:
            parts.append(f'<p class="more"><a href="{escape(solution.docsUrl)}">Read more in the docs</a></p>')
        parts.append("</section>")
    else:
        parts.append('<section class="card solution unknown"><p class="label">Likely problem</p>'
                     "<p>Venom has no specific advice for this error. Start at the highlighted line below: it is the newest line of "
                     "your own code that was running when the error was raised.</p></section>")

    # The stack: the frames on the left, the source of the chosen frame on the right
    parts.append('<section class="card stack"><div class="frames" role="tablist" aria-label="Stack frames">')
    pending: list = []

    def frameButton(index: int, frame: "Frame") -> str:
        cls = "frame" + (" app" if frame.isApplication else " library") + (" active" if index == opened else "")
        return (f'<button type="button" class="{cls}" data-frame="{index}"><span class="file">{escape(frame.file)}'
                f'<b>:{frame.line}</b></span><span class="function">{escape(frame.function)}()</span></button>')

    def flush() -> None:
        if not pending:
            return
        label = f"{len(pending)} framework frame{'s' if len(pending) != 1 else ''}"
        isOpen = " open" if any(index == opened for index, _frame in pending) else ""
        parts.append(f'<details class="library-group"{isOpen}><summary>{label}</summary>'
                     + "".join(frameButton(index, frame) for index, frame in pending) + "</details>")
        pending.clear()

    for index, frame in enumerate(newestFirst):
        if not frame.isApplication:
            pending.append((index, frame))
            continue
        flush()
        parts.append(frameButton(index, frame))
    flush()
    parts.append('</div><div class="sources">')
    for index, frame in enumerate(newestFirst):
        cls = "source" + (" active" if index == opened else "") + (" app" if frame.isApplication else "")
        parts.append(f'<article class="{cls}" data-source="{index}"><h3><code>{escape(frame.file)}</code> line {frame.line}, '
                     f"in {escape(frame.function)}()</h3>{_codeBlock(frame)}</article>")
    parts.append("</div></section>")

    # What led to it
    causes = _chain(error)
    if causes:
        items = "".join(f"<li><code>{escape(type(cause).__name__)}</code> {escape(str(cause))}</li>" for cause in causes)
        parts.append(f'<section class="card details"><h2>Caused by</h2><ol class="causes">{items}</ol></section>')

    # The request
    if request is not None:
        query, headers = _requestRows(request)
        parts.append('<section class="card details"><h2>Request</h2>'
                     f'<p class="line"><span class="badge method">{escape(method)}</span> <code class="url">{escape(url)}</code></p>'
                     f"<h3>Query string</h3>{_table(query, 'The address has no query string.')}"
                     f"<h3>Request headers</h3>{_table(headers, 'The request has no headers.')}</section>")

    parts.append('<footer>This page shows because APP_DEBUG is on. Turn it off in production: visitors then see a plain error page, '
                 "and the error is written to the log.</footer></main>"
                 f'<textarea id="markdown" hidden>{escape(_markdown(error, frames, solution, method, url))}</textarea>'
                 f"<script>{_SCRIPT}</script></body></html>")
    return "".join(parts)


_THEME_SCRIPT = """
(function(){try{var saved=localStorage.getItem('venom-error-theme');
var dark=saved?saved==='dark':window.matchMedia('(prefers-color-scheme: dark)').matches;
if(dark)document.documentElement.classList.add('dark');}catch(e){}})();
"""

_SCRIPT = """
(function(){
var root=document.documentElement;root.classList.add('js');
var frames=document.querySelectorAll('[data-frame]'),sources=document.querySelectorAll('[data-source]');
function show(index){
  frames.forEach(function(b){b.classList.toggle('active',b.getAttribute('data-frame')===index);});
  sources.forEach(function(s){s.classList.toggle('active',s.getAttribute('data-source')===index);});
}
frames.forEach(function(b){b.addEventListener('click',function(){show(b.getAttribute('data-frame'));});});
var theme=document.querySelector('[data-theme]');
if(theme)theme.addEventListener('click',function(){
  var dark=!root.classList.contains('dark');root.classList.toggle('dark',dark);
  try{localStorage.setItem('venom-error-theme',dark?'dark':'light');}catch(e){}
});
var copy=document.querySelector('[data-copy]');
if(copy)copy.addEventListener('click',function(){
  var text=document.getElementById('markdown').value;
  function done(){copy.textContent='Copied';setTimeout(function(){copy.textContent='Copy as Markdown';},1500);}
  if(navigator.clipboard&&navigator.clipboard.writeText){navigator.clipboard.writeText(text).then(done);}
  else{var area=document.getElementById('markdown');area.hidden=false;area.select();document.execCommand('copy');area.hidden=true;done();}
});
})();
"""

_STYLES = """
:root{--page:#f3f4f6;--card:#fff;--line:#e5e7eb;--ink:#111827;--soft:#4b5563;--faint:#9ca3af;--red:#dc2626;--red-soft:#fef2f2;
--red-ink:#991b1b;--green:#15803d;--green-soft:#f0fdf4;--green-line:#bbf7d0;--code:#f9fafb;--hover:#f3f4f6;--active:#fee2e2;--bar:#fff}
html.dark{--page:#0b0f19;--card:#111827;--line:#1f2937;--ink:#f3f4f6;--soft:#9ca3af;--faint:#6b7280;--red:#f87171;--red-soft:#2a1215;
--red-ink:#fecaca;--green:#4ade80;--green-soft:#0d2318;--green-line:#14532d;--code:#0f1623;--hover:#1a2233;--active:#3b1519;--bar:#111827}
*{box-sizing:border-box}
body{margin:0;background:var(--page);color:var(--ink);font:15px/1.6 Outfit,ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
-webkit-font-smoothing:antialiased}
code,pre,.file,.function,.url{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
.bar{display:flex;align-items:center;gap:14px;padding:10px 24px;background:var(--bar);border-bottom:1px solid var(--line);font-size:13px;color:var(--soft)}
.brand{font-weight:700;color:var(--red);letter-spacing:.02em}.version b{color:var(--ink);font-weight:600}.space{flex:1}
.bar button{font:inherit;color:var(--soft);background:transparent;border:1px solid var(--line);border-radius:8px;padding:5px 11px;cursor:pointer}
.bar button:hover{color:var(--ink);background:var(--hover)}
main{max-width:1280px;margin:0 auto;padding:24px 24px 64px;display:grid;gap:16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;min-width:0}
.what{padding:24px 28px}
.kind{margin:0 0 8px;font-size:14px;font-weight:600;color:var(--red)}.module{color:var(--faint);font-weight:400}
h1{margin:0;font-size:26px;line-height:1.3;font-weight:650;letter-spacing:-.01em;overflow-wrap:anywhere}
.meta{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin:16px 0 0}
.badge{display:inline-block;padding:2px 9px;border-radius:6px;font-size:12px;font-weight:700;letter-spacing:.03em}
.badge.status{background:var(--red-soft);color:var(--red)}.badge.method{background:var(--hover);color:var(--soft)}
.url{font-size:13px;color:var(--soft);overflow-wrap:anywhere}
.where{margin:10px 0 0;color:var(--soft);font-size:14px}.where code{font-size:13px;color:var(--ink)}
.solution{padding:20px 28px;background:var(--green-soft);border-color:var(--green-line)}
.solution .label{margin:0 0 4px;font-size:12px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;color:var(--green)}
.solution h2{margin:0 0 8px;font-size:18px}.solution p{margin:0 0 8px}.solution p:last-child{margin-bottom:0}
.solution.unknown{background:var(--card);border-color:var(--line)}.solution.unknown .label{color:var(--faint)}
.command{margin:10px 0 0;padding:10px 14px;border-radius:8px;background:#0f172a;color:#e2e8f0;font-size:13px;overflow-x:auto}
a{color:var(--red)}
.stack{display:grid;grid-template-columns:minmax(260px,360px) minmax(0,1fr);overflow:hidden}
.frames{border-right:1px solid var(--line);max-height:640px;overflow-y:auto}
.frame{display:block;width:100%;text-align:left;padding:10px 16px;border:0;border-bottom:1px solid var(--line);background:transparent;
color:var(--ink);cursor:pointer;font:inherit}
.frame:hover{background:var(--hover)}.frame.active{background:var(--active);box-shadow:inset 3px 0 0 var(--red)}
.frame .file{display:block;font-size:12.5px;overflow-wrap:anywhere}.frame .file b{color:var(--red);font-weight:600}
.frame .function{display:block;font-size:12px;color:var(--soft)}
.frame.library .file{color:var(--soft)}
.library-group summary{padding:8px 16px;font-size:12.5px;color:var(--faint);cursor:pointer;border-bottom:1px solid var(--line)}
.library-group summary:hover{color:var(--ink)}
.sources{min-width:0}
.source h3{margin:0;padding:10px 16px;font-size:13px;font-weight:600;border-bottom:1px solid var(--line);background:var(--code);overflow-wrap:anywhere}
.source pre{margin:0;padding:10px 0;overflow-x:auto;font-size:13px;line-height:1.7}
.source pre span.line,.source pre span.current{display:block;padding:0 16px;white-space:pre}
.source pre span.current{background:var(--red-soft);color:var(--red-ink);box-shadow:inset 3px 0 0 var(--red)}
.number{display:inline-block;width:44px;color:var(--faint);user-select:none}
.source{border-bottom:1px solid var(--line)}.source:not(.app){display:none}
.js .source{display:none;border-bottom:0}.js .source.active{display:block}
.details{padding:20px 28px}.details h2{margin:0 0 12px;font-size:17px}
.details h3{margin:18px 0 8px;font-size:12px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;color:var(--faint)}
.details .line{margin:0}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{text-align:left;padding:7px 10px;border-top:1px solid var(--line);vertical-align:top;overflow-wrap:anywhere}
th{width:230px;color:var(--soft);font-weight:500;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
td{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
.none{margin:0;color:var(--faint);font-size:14px}
.causes{margin:0;padding-left:20px}.causes li{margin-bottom:6px;overflow-wrap:anywhere}.causes code{color:var(--red);font-size:13px}
footer{color:var(--faint);font-size:13px;padding:0 4px}
@media (max-width:820px){
  .stack{grid-template-columns:minmax(0,1fr)}.frames{border-right:0;border-bottom:1px solid var(--line);max-height:260px}
  main{padding:16px 12px 48px}.what,.solution,.details{padding:18px}h1{font-size:21px}.bar{padding:10px 12px;flex-wrap:wrap}.version{display:none}
  th{width:120px}
}
"""

__all__ = ["renderErrorPage", "statusPage"]
