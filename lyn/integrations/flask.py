"""Flask integration: mounts `/_lyn/*` endpoints and registers `{{ lyn("Component", ...) }}` Jinja2 helper."""

from __future__ import annotations

from typing import Any

from ..http.app import App
from ..project import Project
from ..runtime.raw_html import RawHtml
from .wsgi import WsgiMiddleware


def init_flask(flask_app: Any, path_or_project: str | Project | App, *, hot: bool = False) -> App:
    """Attaches Lyn Python to an existing Flask app without extra dependencies.

    - Wraps `flask_app.wsgi_app` with `WsgiMiddleware` to serve `/_lyn/*`
    - Registers `lyn(component_name, **props)` as a Jinja2 template global returning safe HTML
    """
    if isinstance(path_or_project, App):
        lyn_app = path_or_project
    elif isinstance(path_or_project, Project):
        lyn_app = App(path_or_project)
    else:
        lyn_app = App.from_config(path_or_project, hot=hot)

    flask_app.wsgi_app = WsgiMiddleware(flask_app.wsgi_app, lyn_app)

    def lyn_template_helper(component_name: str, **props: Any) -> RawHtml:
        html, _ = lyn_app.project.render_fragment(component_name, props, include_scripts=True)
        return RawHtml(html)

    if hasattr(flask_app, "jinja_env") and hasattr(flask_app.jinja_env, "globals"):
        flask_app.jinja_env.globals["lyn"] = lyn_template_helper
    elif hasattr(flask_app, "add_template_global"):
        flask_app.add_template_global(lyn_template_helper, name="lyn")

    return lyn_app
