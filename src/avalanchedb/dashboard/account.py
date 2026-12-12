"""Signing in and out of the dashboard.

A visitor signs in on the `/login` page; the API checks the password and returns a session token, which
is kept in the visitor's own Flask session cookie (signed with AVALANCHEDB_SECRET_KEY) and sent with every API
request made on their behalf (`avalanchedb.dashboard.client`). Nobody else's visit shares it. A visitor who
has not signed in is a guest.
"""

from dash import Dash, Input, Output, State, dcc, html, no_update

from avalanchedb.dashboard.client import SESSION_KEY, ApiClient, ApiError
from avalanchedb.deployment import is_public

SESSION_HOURS = 12


def layout() -> html.Div:
    return html.Div(
        [
            html.Section(
                [
                    html.H2("Sign in"),
                    html.P(
                        "Guests can look up single stars and explore the predefined surveys. Users can also "
                        "filter, query lists of stars and download; administrators can fetch, refresh, "
                        "re-fit and ingest.",
                        className="muted",
                    ),
                    html.Div(
                        [
                            dcc.Input(
                                id="login-user", type="text", placeholder="user name", autoComplete="username"
                            ),
                            dcc.Input(
                                id="login-password",
                                type="password",
                                placeholder="password",
                                n_submit=0,
                                autoComplete="current-password",
                            ),
                            html.Button("Sign in", id="login-go", n_clicks=0, className="primary"),
                        ],
                        className="filter-row",
                    ),
                    html.Div(id="login-message"),
                ],
                className="card",
            )
        ],
        id="page-login",
        hidden=True,
    )


def store_token(token: str | None) -> None:
    """Keep (or, with None, forget) the visitor's session token in their Flask session."""
    from flask import session

    if token:
        session[SESSION_KEY] = token
        session.permanent = True
    else:
        session.pop(SESSION_KEY, None)


def register(app: Dash, api: ApiClient) -> None:
    """Add the sign-in and sign-out callbacks and the header's user box to `app`."""
    app.server.permanent_session_lifetime = SESSION_HOURS * 3600  # seconds are accepted
    # assigned, not setdefault: Flask already holds these keys (SameSite unset, Secure off)
    app.server.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.server.config["SESSION_COOKIE_HTTPONLY"] = True
    app.server.config["SESSION_COOKIE_SECURE"] = is_public()

    @app.callback(
        Output("login-message", "children"),
        Output("signed-in", "data", allow_duplicate=True),
        Output("url", "pathname", allow_duplicate=True),
        Input("login-go", "n_clicks"),
        Input("login-password", "n_submit"),
        State("login-user", "value"),
        State("login-password", "value"),
        State("signed-in", "data"),
        prevent_initial_call=True,
    )
    def sign_in(_clicks: int, _submitted: int, user: str | None, password: str | None, count: int | None):  # noqa: ANN202
        if not (user or "").strip() or not password:
            return (
                html.Div("Enter your user name and password.", className="notice error"),
                no_update,
                no_update,
            )
        try:
            answer = api.login(user.strip(), password)
        except ApiError as error:
            return html.Div(str(error), className="notice error"), no_update, no_update
        store_token(answer["token"])
        return None, (count or 0) + 1, "/"

    @app.callback(
        Output("signed-in", "data", allow_duplicate=True),
        Output("url", "pathname", allow_duplicate=True),
        Input("logout", "n_clicks"),
        State("signed-in", "data"),
        prevent_initial_call=True,
    )
    def sign_out(clicks: int, count: int | None):  # noqa: ANN202
        if not clicks:
            return no_update, no_update
        store_token(None)
        return (count or 0) + 1, "/"

    @app.callback(
        Output("user-box", "children"),
        Output("nav-admin", "style"),
        Output("nav-login", "style"),
        Output("logout", "hidden"),
        Input("url", "pathname"),
        Input("signed-in", "data"),
    )
    def show_user(_pathname: str | None, _signed_in: object):  # noqa: ANN202
        """Who is signed in, and the links that role may use."""
        shown, hidden = {}, {"display": "none"}
        who = api.me()
        if who["open"]:
            return "Open access (no accounts set up)", shown, hidden, True
        if who["role"] == "guest":
            return "Guest", hidden, shown, True
        return f"{who['name']} ({who['role']})", shown if who["role"] == "admin" else hidden, hidden, False
