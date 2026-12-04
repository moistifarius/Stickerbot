"""Gallery: pure logic. Settings, cookie, host and CSRF checks, throttle, rate limit, small helpers."""
import zlib

import pytest
from yarl import URL

import helpers as hp
from stickerbot.features.gallery import auth, files, settings
from stickerbot.features.gallery.common import can, role_of

import support_gallery as sg


class Clk:
    def __init__(self, t=1000.0):
        self.t = t

    def now(self):
        return self.t


# ----------------------------------------------------------------------- settings
def test_settings_default_is_off_and_fails_closed(tmp_path):
    t = sg.make(tmp_path)
    cfg = settings.read(t.app)
    assert cfg.enabled is False and cfg.bind == "127.0.0.1" and cfg.grace == 60
    assert settings.problem(cfg) == "auth-mode"


@pytest.mark.parametrize("env,code", [
    ({"GALLERY_AUTH": "both"}, "auth-mode"),
    ({"GALLERY_AUTH": "password", "GALLERY_TOKEN": "short"}, "token-short"),
    ({"GALLERY_AUTH": "access"}, "access-settings"),
    ({"GALLERY_AUTH": "access", "CF_ACCESS_TEAM_DOMAIN": "evil.example.com", "CF_ACCESS_AUD": "x"}, "access-settings"),
    ({"GALLERY_AUTH": "access", "CF_ACCESS_TEAM_DOMAIN": "t"}, "access-settings"),
    (sg.password_env(GALLERY_PUBLIC_URL="https://x.example.com/path"), "public-url"),
    (sg.password_env(GALLERY_PUBLIC_URL="ftp://x.example.com"), "public-url"),
    (sg.password_env(GALLERY_BIND="not-an-address"), "bind-address"),
    (sg.password_env(GALLERY_SESSION_DAYS="seven"), "bad-value:GALLERY_SESSION_DAYS"),
    (sg.password_env(GALLERY_DELETE_GRACE="soon"), "bad-value:GALLERY_DELETE_GRACE"),
    (sg.password_env(GALLERY_CSP="maybe"), "bad-value:GALLERY_CSP"),
])
def test_settings_problem_codes_and_bad_values_never_raise(tmp_path, env, code):
    t = sg.make(tmp_path, env)                       # a typo must not end the process (cfg.env would SystemExit)
    assert settings.problem(settings.read(t.app)) == code


def test_settings_good_modes_and_clamping(tmp_path):
    t = sg.make(tmp_path, sg.password_env(GALLERY_DELETE_GRACE="99999", GALLERY_SESSION_DAYS="0",
                                          GALLERY_BIND="0.0.0.0", GALLERY_HOSTS="Pics.Local:8790, other"))
    cfg = settings.read(t.app)
    assert settings.problem(cfg) is None
    assert cfg.grace == 3600 and cfg.session_days == 1 and cfg.hosts == {"pics.local:8790", "other"}
    a = settings.read(sg.make(tmp_path / "a", sg.access_env(GALLERY_ADMINS="A@Example.com, b@example.com")).app)
    assert settings.problem(a) is None and a.admins == {"a@example.com", "b@example.com"}
    assert a.aud == {sg.AUD}                         # the AUD tag keeps its case


def test_token_is_never_shown_in_repr(tmp_path):
    cfg = settings.read(sg.make(tmp_path, sg.password_env()).app)
    assert sg.PASSWORD not in repr(cfg)


@pytest.mark.parametrize("team,issuer", [
    ("myteam", "https://myteam.cloudflareaccess.com"),
    ("myteam.cloudflareaccess.com", "https://myteam.cloudflareaccess.com"),
    ("https://MyTeam.cloudflareaccess.com/", "https://myteam.cloudflareaccess.com"),
    ("http://myteam.cloudflareaccess.com", None), ("myteam.example.com", None), ("", None),
    ("evil.com/.cloudflareaccess.com", None), ("my team", None),
])
def test_team_issuer(team, issuer):
    assert settings.team_issuer(team) == issuer


def test_public_authority():
    assert settings.public_authority("https://Pics.Example.com") == "pics.example.com"
    assert settings.public_authority("http://pics.example.com:8080/") == "pics.example.com:8080"
    assert settings.public_authority("https://pics.example.com/x") is None
    assert settings.public_authority("") is None and settings.public_authority("pics.example.com") is None
    assert settings.public_authority("https://u:p@pics.example.com") is None


def test_roles_and_permissions(tmp_path):
    pw = settings.read(sg.make(tmp_path / "a", sg.password_env()).app)
    ac = settings.read(sg.make(tmp_path / "b", sg.access_env()).app)
    assert role_of(pw, "password") == "admin" and role_of(pw, None) == "none"
    assert role_of(ac, sg.ADMIN) == "admin" and role_of(ac, sg.VIEWER) == "viewer"
    assert all(can(ac, "admin").values())
    assert not any(can(ac, "viewer").values())
    tag = settings.read(sg.make(tmp_path / "c", sg.access_env(GALLERY_VIEWERS_CAN_TAG="1")).app)
    assert can(tag, "viewer") == {"retag": True, "delete": False, "move": False, "restore": False}
    nobody = settings.read(sg.make(tmp_path / "d", sg.access_env(GALLERY_VIEWERS_CAN_TAG="1", GALLERY_ADMINS="")).app)
    assert not can(nobody, "viewer")["retag"]        # no admin listed: nobody changes anything


# ----------------------------------------------------------------------- cookie
def test_cookie_roundtrip_expiry_and_tampering():
    key = auth.cookie_key("a long enough password")
    c = auth.make_cookie(key, 1000, 7)
    assert c.startswith("v1.") and auth.check_cookie(key, c, 1000)
    assert auth.check_cookie(key, c, 1000 + 7 * 86400 - 1)
    assert not auth.check_cookie(key, c, 1000 + 7 * 86400)               # expired
    assert not auth.check_cookie(auth.cookie_key("another password!!"), c, 1000)
    v, exp, sig = c.split(".")
    for bad in (None, "", "v1", f"v2.{exp}.{sig}", f"v1.{int(exp) + 1}.{sig}", f"v1.{exp}.{sig}x", f"v1.-5.{sig}",
                f"v1.{'9' * 13}.{sig}", f"v1.{exp}", f"v1..{sig}", c + ".more", "v1." + "9" * 300):
        assert not auth.check_cookie(key, bad, 1000), bad


# ----------------------------------------------------------------------- host, fetch metadata, csrf
@pytest.mark.parametrize("host,extra,ok", [
    ("127.0.0.1:8790", set(), True), ("localhost", set(), True), ("LOCALHOST:1", set(), True),
    ("192.168.1.5", set(), True), ("[::1]:8790", set(), True), ("::1", set(), True),
    ("pics.example.com", set(), False), ("pics.example.com:8790", set(), False), ("", set(), False),
    ("pics.example.com", {"pics.example.com"}, True), ("Pics.Example.com", {"pics.example.com"}, True),
    ("pics.example.com:9", {"pics.example.com"}, False), ("pics.example.com:9", {"pics.example.com:9"}, True),
    ("127.0.0.1.evil.com", set(), False),
])
def test_host_allowed(host, extra, ok):
    assert auth.host_allowed(host, frozenset(extra)) is ok


def test_cloudflare_markers_case_insensitive():
    from multidict import CIMultiDict
    for h in ("cf-ray", "CDN-LOOP", "cf-connecting-ip", "Cf-Visitor", "cf-access-jwt-assertion"):
        assert auth.has_cloudflare_marker(CIMultiDict({h: "x"}))
    assert not auth.has_cloudflare_marker(CIMultiDict({"X-Forwarded-For": "1.2.3.4"}))


def test_cross_site_fetch_allows_only_top_level_navigation():
    from multidict import CIMultiDict as H_
    nav = H_({"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"})
    assert not auth.cross_site_fetch("GET", nav)
    assert auth.cross_site_fetch("POST", nav)
    assert auth.cross_site_fetch("GET", H_({"Sec-Fetch-Site": "same-site", "Sec-Fetch-Mode": "cors"}))
    assert auth.cross_site_fetch("GET", H_({"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Dest": "image"}))
    for ok in ({}, {"Sec-Fetch-Site": "same-origin"}, {"Sec-Fetch-Site": "none"}):
        assert not auth.cross_site_fetch("GET", H_(ok))


def _w(**over):
    from multidict import CIMultiDict
    h = {"X-Requested-With": "stickerbot-gallery", "Origin": "http://127.0.0.1:8790", "Host": "127.0.0.1:8790"}
    h.update(over)
    return CIMultiDict({k: v for k, v in h.items() if v is not None})


@pytest.mark.parametrize("over,ctype,problem", [
    ({}, "application/json", None),
    ({"X-Requested-With": None}, "application/json", "missing X-Requested-With header"),
    ({"X-Requested-With": "other"}, "application/json", "missing X-Requested-With header"),
    ({}, "text/plain", "Content-Type must be application/json"),
    ({}, "application/x-www-form-urlencoded", "Content-Type must be application/json"),
    ({"Sec-Fetch-Site": "cross-site"}, "application/json", "cross-site request"),
    ({"Sec-Fetch-Site": "same-site"}, "application/json", "cross-site request"),
    ({"Sec-Fetch-Site": "same-origin"}, "application/json", None),
    ({"Origin": None}, "application/json", "missing Origin header"),
    ({"Origin": "http://evil.example"}, "application/json", "Origin does not match Host"),
    ({"Origin": "http://127.0.0.1:9999"}, "application/json", "Origin does not match Host"),
    ({"Origin": "null"}, "application/json", "Origin does not match Host"),
    ({"Origin": "ftp://127.0.0.1:8790"}, "application/json", "Origin does not match Host"),
    ({"Origin": "HTTP://127.0.0.1:8790"}, "application/json", None),
])
def test_csrf_problem(over, ctype, problem):
    assert auth.csrf_problem("POST", _w(**over), ctype) == problem


def test_csrf_accepts_the_public_origin_only_when_configured():
    h = _w(Origin="https://pics.example.com", Host="127.0.0.1:8790")
    assert auth.csrf_problem("POST", h, "application/json") == "Origin does not match Host"
    assert auth.csrf_problem("POST", h, "application/json", "pics.example.com") is None
    assert auth.csrf_problem("POST", _w(Origin="https://other.example.com"), "application/json",
                             "pics.example.com") == "Origin does not match Host"


# ----------------------------------------------------------------------- throttle, rate limit
def test_login_throttle_locks_after_five_and_unlocks():
    clk = Clk()
    th = auth.LoginThrottle(clk)
    assert [th.failure() for _ in range(5)] == [False, False, False, False, True]
    assert th.retry_after() == 300
    clk.t += 299
    assert th.retry_after() == 1
    clk.t += 2
    assert th.retry_after() == 0
    assert th.failure() is False                      # a fresh window


def test_login_throttle_window_forgets_old_failures_and_success_resets():
    clk = Clk()
    th = auth.LoginThrottle(clk)
    for _ in range(4):
        th.failure()
    clk.t += 301
    assert th.failure() is False                      # the four are outside the 300 s window
    for _ in range(3):
        th.failure()
    th.success()
    assert [th.failure() for _ in range(4)] == [False] * 4


def test_rate_limiter_burst_then_refill_per_identity():
    clk = Clk()
    rl = auth.RateLimiter(clk)
    assert [rl.take("a") for _ in range(20)] == [0.0] * 20
    wait = rl.take("a")
    assert 0 < wait <= 0.2
    assert rl.take("b") == 0.0                        # another identity has its own bucket
    clk.t += 1
    assert rl.take("a") == 0.0                        # five tokens came back


def test_rate_limiter_does_not_grow_without_bound():
    clk = Clk()
    rl = auth.RateLimiter(clk)
    for i in range(1200):
        clk.t += 0.1
        rl.take(f"k{i}")
    assert len(rl.buckets) < 1100


def test_ident_tag_hides_the_identity():
    tag = auth.ident_tag("someone@example.com")
    assert len(tag) == 8 and "someone" not in tag and tag == auth.ident_tag("someone@example.com")


# ----------------------------------------------------------------------- files helpers
def test_vtag_changes_with_the_path():
    assert files.vtag("ab/abc.webp") == "%08x" % zlib.crc32(b"1|ab/abc.webp")
    assert files.vtag("ab/abc.webp") != files.vtag("ab/abd.webp")


def test_gunzip_capped_refuses_a_bomb_and_garbage():
    import gzip
    assert files.gunzip_capped(gzip.compress(b'{"layers":[]}')) == b'{"layers":[]}'
    with pytest.raises(files.ThumbError):
        files.gunzip_capped(gzip.compress(b"0" * 5000), limit=1000)
    with pytest.raises(files.ThumbError):
        files.gunzip_capped(b"not gzip")
    with pytest.raises(files.ThumbError):
        files.gunzip_capped(gzip.compress(b"x" * 100)[:-6])        # truncated stream
