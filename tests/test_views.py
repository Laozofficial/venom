"""Fang through the framework: layouts, components, generators and the cache folder."""

from starlette.testclient import TestClient

from venom.foundation.application import Application


def run(console, *argv):
    app, stdout, stderr = console
    code = app.run(list(argv))
    return code, stdout.getvalue(), stderr.getvalue()


def write(project, relativePath, content):
    path = project / relativePath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def test_layouts_components_and_errors_through_the_kernel(project):
    write(project, "resources/views/layouts/app.fang.html",
          "<title>@yield('title', $appName)</title><body>@yield('content')@stack('scripts')</body>")
    write(project, "resources/views/components/alert.fang.html",
          "@props(['type' => 'info'])<div {{ $attributes.merge({'class': 'alert-' + $type}) }}>{{ $slot }}</div>")
    write(project, "resources/views/posts/index.fang.html", """@extends('layouts.app')
@section('title', 'Posts')
@section('content')
<x-alert type="warning" id="top">{{ count($posts) }} posts</x-alert>
<ul>@foreach($posts as $post)<li class="{{ $loop.odd ? 'odd' : 'even' }}">{{ $post.title }}</li>@endforeach</ul>
@endsection
@push('scripts')<script>ready()</script>@endpush
""")
    write(project, "resources/views/posts/broken.fang.html", "<h1>ok</h1>\n{{ $nope }}")
    write(project, "routes/web.py", """
from venom import Route, view

Route.get('/posts', lambda: view('posts.index', {'posts': [{'title': 'A <1>'}, {'title': 'B'}]}))
Route.get('/broken', lambda: view('posts.broken'))
Route.get('/chained', lambda: view('posts.broken').with_('nope', 'set'))
""")
    http = TestClient(Application(project).asgi(), raise_server_exceptions=False)

    page = http.get("/posts")
    assert page.status_code == 200
    assert "<title>Posts</title>" in page.text
    assert '<div class="alert-warning" id="top">2 posts</div>' in page.text
    assert '<li class="odd">A &lt;1&gt;</li><li class="even">B</li>' in page.text
    assert page.text.rstrip().endswith("<script>ready()</script></body>")

    assert http.get("/chained").text.endswith("set")

    broken = http.get("/broken")
    assert broken.status_code == 500
    assert "Undefined variable $nope" in broken.text and "posts.broken" in broken.text and "line 2" in broken.text


def test_make_component_and_view_commands(project, console):
    code, out, _ = run(console, "make:component", "forms.input")
    assert code == 0, out
    component = project / "resources/views/components/forms/input.fang.html"
    assert component.exists() and "@props(" in component.read_text() and "{{ $slot }}" in component.read_text()
    assert "<x-forms.input>" in out

    code, out, _ = run(console, "make:view", "posts.index")
    assert code == 0 and "{{ $appName }}" in (project / "resources/views/posts/index.fang.html").read_text()

    (project / "storage/framework/views").mkdir(parents=True)
    code, out, _ = run(console, "view:cache")
    assert code == 0 and "3 views" in out, out
    assert list((project / "storage/framework/views").glob("*.py"))
    # view:cache leaves a marker: while it is there, templates are read once and not checked again
    from venom.view import VIEWS_CACHED_MARKER, _watchesViewFiles
    assert (project / "storage/framework/views" / VIEWS_CACHED_MARKER).exists()
    from venom.support.config import setConfig
    setConfig("app.debug", False)
    assert _watchesViewFiles(project / "storage/framework/views") is False
    # While developing (debug on) an edit must show at once, cached or not
    setConfig("app.debug", True)
    assert _watchesViewFiles(project / "storage/framework/views") is True
    setConfig("view.check_timestamps", False)
    assert _watchesViewFiles(project / "storage/framework/views") is False
    setConfig("view.check_timestamps", None)
    setConfig("app.debug", False)
    code, out, _ = run(console, "view:clear")
    assert code == 0 and "3 files removed" in out
    assert not list((project / "storage/framework/views").glob("*.py"))
    assert not (project / "storage/framework/views" / VIEWS_CACHED_MARKER).exists()
    assert _watchesViewFiles(project / "storage/framework/views") is True
