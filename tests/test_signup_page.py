"""The one HTML page: served at / and /signup, and only calls JSON routes
that actually exist."""

import re

from fastapi.testclient import TestClient

from jim.app import app
from jim.web import auth_routes, garmin_routes


def test_signup_page_is_served_and_wired_to_real_routes():
    c = TestClient(app)
    for path in ("/", "/signup"):
        r = c.get(path)
        assert r.status_code == 200 and "text/html" in r.headers["content-type"]
    html = c.get("/signup").text
    routes = {rt.path for r in (auth_routes.router, garmin_routes.router) for rt in r.routes}
    called = set(re.findall(r'"(/(?:auth|settings|api)/[a-z/]+?)"', html)) | {"/auth/signup",
                                                                              "/auth/login"}
    assert called <= routes, called - routes
    assert "/mcp/?token=" in html


def test_skill_file_downloads():
    r = TestClient(app).get("/skill/jim-coach.md")
    assert r.status_code == 200 and "name: jim-coach" in r.text
    assert "attachment" in r.headers["content-disposition"]
