"""Simulate a browser completing a Keycloak OIDC login for Outline / Nextcloud / Gitea.
Verifies the FIRST login succeeds (no error-then-refresh).

Usage: python test-oidc-login.py [outline|gitea|nextcloud|all] [username]
"""
import re
import sys
import requests

KC_PASS = "changeme123"
USERS = {"outline": "carlos.rivera", "gitea": "rachel.kim", "nextcloud": "tom.baker"}


def keycloak_login(session, auth_url, user, extra_cookies=None):
    """Complete the Keycloak login form; return the app-callback response."""
    r = session.get(auth_url, allow_redirects=True)
    assert r.status_code == 200, f"keycloak login page: {r.status_code} {r.url}"
    m = re.search(r'<form[^>]+action="([^"]+)"', r.text)
    assert m, "no login form found on keycloak page"
    action = m.group(1).replace("&amp;", "&")
    r2 = session.post(action, data={"username": user, "password": KC_PASS},
                      allow_redirects=False)
    assert r2.status_code in (301, 302, 303), \
        f"keycloak credential POST -> {r2.status_code}: {r2.text[:300]}"
    cb = r2.headers["Location"]
    assert "error" not in cb.lower(), f"keycloak returned error redirect: {cb}"
    return session.get(cb, allow_redirects=False, cookies=extra_cookies)


def _abs(url, base):
    return url if url.startswith("http") else base + url


def test_outline(user):
    s = requests.Session()
    r = s.get("http://localhost:6030/auth/oidc", allow_redirects=False)
    assert r.status_code == 302, f"/auth/oidc -> {r.status_code}"
    # Python's http.cookiejar refuses to return Domain=localhost cookies
    # (RFC-strictness quirk; real browsers and curl handle them fine).
    # Capture oauth_csrf and send it explicitly on the callback request.
    csrf = None
    for sc in r.headers.get("Set-Cookie", "").split(","):
        if sc.strip().startswith("oauth_csrf="):
            csrf = sc.strip().split("=", 1)[1].split(";")[0]
    assert csrf, "outline did not set oauth_csrf cookie"
    resp = keycloak_login(s, r.headers["Location"], user,
                          extra_cookies={"oauth_csrf": csrf})
    loc = resp.headers.get("Location", "")
    print(f"  callback -> {resp.status_code} Location: {loc}")
    assert resp.status_code == 302 and "notice=" not in loc, \
        f"first login failed: {loc or resp.text[:200]}"
    r = s.post(_abs(loc, "http://localhost:6030") and "http://localhost:6030/api/auth.info")
    assert r.status_code == 200, f"auth.info -> {r.status_code}"
    data = r.json()["data"]
    print(f"  OK: logged in as {data['user']['email']} (team: {data['team']['name']})")


def test_gitea(user):
    s = requests.Session()
    r = s.get("http://localhost:6031/user/oauth2/keycloak", allow_redirects=False)
    assert r.status_code in (302, 303, 307), f"gitea oauth2 start -> {r.status_code}"
    resp = keycloak_login(s, r.headers["Location"], user)
    loc = resp.headers.get("Location", "")
    print(f"  callback -> {resp.status_code} Location: {loc}")
    assert resp.status_code in (302, 303), f"callback failed: {resp.status_code}"
    if "link_account" in loc:
        # standard Gitea first-login: one-click "Complete New Account"
        page = s.get(_abs(loc, "http://localhost:6031"))
        form = re.search(r'<form[^>]+action="/user/link_account_signup"[^>]*>(.*?)</form>',
                         page.text, re.S)
        inputs = dict(re.findall(r'name="([^"]+)"[^>]*value="([^"]*)"', form.group(1)))
        resp = s.post("http://localhost:6031/user/link_account_signup",
                      data=inputs, allow_redirects=False)
        print(f"  one-click signup -> {resp.status_code} {resp.headers.get('Location')}")
        assert resp.status_code in (302, 303), "signup failed"
    settings = s.get("http://localhost:6031/user/settings", allow_redirects=False)
    assert settings.status_code == 200 and user in settings.text, \
        f"not logged in after first login: settings -> {settings.status_code}"
    print(f"  OK: logged in as {user}")


def test_nextcloud(user):
    s = requests.Session()
    r = s.get("http://localhost:6032/apps/user_oidc/login/1", allow_redirects=False)
    assert r.status_code in (302, 303), f"user_oidc start -> {r.status_code}: {r.text[:200]}"
    resp = keycloak_login(s, r.headers["Location"], user)
    print(f"  callback -> {resp.status_code} Location: {resp.headers.get('Location')}")
    assert resp.status_code in (200, 302, 303), f"callback failed: {resp.status_code} {resp.text[:300]}"
    who = s.get("http://localhost:6032/ocs/v2.php/cloud/user",
                headers={"OCS-APIRequest": "true"})
    assert who.status_code == 200 and "<status>ok</status>" in who.text, \
        f"ocs user -> {who.status_code} (first-login FAILED)"
    print(f"  OK: logged in as {user}")


if __name__ == "__main__":
    which = sys.argv[1] if len(sys.argv) > 1 else "all"
    override = sys.argv[2] if len(sys.argv) > 2 else None
    tests = [("outline", test_outline), ("gitea", test_gitea), ("nextcloud", test_nextcloud)]
    failed = False
    for name, fn in tests:
        if which in ("all", name):
            user = override or USERS[name]
            print(f"[{name}] first-login test (user: {user})")
            try:
                fn(user)
            except AssertionError as e:
                print(f"  FAIL: {e}")
                failed = True
    sys.exit(1 if failed else 0)
