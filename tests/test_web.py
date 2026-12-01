"""Web app routes against the real database (read-only, except one decision and some settings that are undone,
and temporary pytest accounts that are removed)."""
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from kkj import settings
from kkj.web import auth
from kkj.web.app import app

USER, PASSWORD = "pytest", "pytest-password-123"
client = TestClient(app)          # signed in as the pytest account by the fixture below
anon = TestClient(app)            # never signed in


def _remove_test_accounts():
    with settings.etl_engine().begin() as c:
        c.execute(text("DELETE FROM auth.app_user WHERE username LIKE 'pytest%'"))
        c.execute(text("DELETE FROM auth.login_event WHERE username LIKE 'pytest%'"))


def _add_account(username, password, role="admin"):
    with settings.etl_engine().begin() as c:
        c.execute(text("INSERT INTO auth.app_user (username, display_name, password_hash, role) VALUES (:u, 'pytest', :h, :r)"),
                  {"u": username, "h": auth.hash_password(password), "r": role})


def _set_role(username, role):
    with settings.etl_engine().begin() as c:
        c.execute(text("UPDATE auth.app_user SET role = :r WHERE username = :u"), {"r": role, "u": username})


@pytest.fixture(scope="module", autouse=True)
def signed_in():
    _remove_test_accounts()
    _add_account(USER, PASSWORD)
    r = client.post("/login", data={"username": USER, "password": PASSWORD}, follow_redirects=False)
    assert r.status_code == 303 and auth.COOKIE in client.cookies
    yield
    _remove_test_accounts()


def _has_decisions():
    with settings.app_engine().connect() as c:
        return c.execute(text("SELECT count(*) FROM brain.action")).scalar() > 0


pytestmark = pytest.mark.skipif(not _has_decisions(), reason="no decisions stored (run python -m kkj.brain.run)")


@pytest.mark.parametrize("path", ["/recommendations", "/recommendations?group=transfer", "/recommendations?view=closed",
                                  "/overview", "/checks", "/status", "/recommendations/summary"])
def test_pages_render(path):
    r = client.get(path)
    assert r.status_code == 200, r.text[:500]
    assert "Traceback" not in r.text


def test_home_redirects_and_old_links_work():
    assert client.get("/", follow_redirects=False).headers["location"] == "/recommendations"
    assert client.get("/decisions/12", follow_redirects=False).headers["location"] == "/recommendations/12"


def test_feed_filters_and_paging():
    r = client.get("/recommendations/feed", params={"group": "transfer", "offset": 0})
    assert r.status_code == 200 and "Transfer" in r.text
    r2 = client.get("/recommendations/feed", params={"group": "transfer", "offset": 25})
    assert r2.status_code == 200


def test_detail_and_exports():
    with settings.app_engine().connect() as c:
        aid = c.execute(text("SELECT action_id FROM brain.action WHERE kind = 'transfer' LIMIT 1")).scalar()
    assert client.get(f"/recommendations/{aid}").status_code == 200
    assert client.get("/recommendations/999999999").status_code == 404
    for path in ["/exports/transfers.xlsx", "/exports/offers.xlsx", "/exports/buying.xlsx", f"/exports/recommendation/{aid}.xlsx"]:
        r = client.get(path)
        assert r.status_code == 200 and r.content[:2] == b"PK", path


def test_response_needs_sign_in_then_records_and_is_undone():
    with settings.app_engine().connect() as c:
        aid = c.execute(text("SELECT action_id FROM brain.action WHERE status = 'open' LIMIT 1")).scalar()
    assert anon.post(f"/recommendations/{aid}/approve", follow_redirects=False).status_code == 303   # nothing recorded
    r = client.post(f"/recommendations/{aid}/approve")
    try:
        assert r.status_code == 200 and "APPROVED" in r.text.upper() and 'id="summary"' in r.text
    finally:
        with settings.etl_engine().begin() as c:                                 # undo
            c.execute(text("DELETE FROM brain.action_event WHERE by = 'pytest'"))
            c.execute(text("""UPDATE brain.action SET status = 'open', decided_at = NULL, decided_by = NULL,
                              decision_note = NULL WHERE action_id = :a"""), {"a": aid})


@pytest.mark.parametrize("path", ["/inventory", "/inventory?branch=KJ2+%2F+Branch+Dharampeth&old_days=180",
                                  "/stock-movement", "/stock-movement?branch=KJ2+%2F+Branch+Dharampeth&product=D+RING&days=7",
                                  "/availability", "/availability?show=available", "/forecast", "/forecast/D%20TOPS",
                                  "/forecast/Diamond%20Half%20Set%20%2B%20Diamond%20Pendant%20Set", "/forecast/NOPE",
                                  "/availability?branch=KJ2+%2F+Branch+Dharampeth&product=D+RING&show=no_sale",
                                  "/stock-categories", "/stock-categories?category=Stone&category=", "/stock-categories?category=Loose&branch=KJ2",
                                  "/sales", "/sales?start=2026-10-01&end=2026-10-31&group=Diamond+Jewellery",
                                  "/insights", "/insights?group=&group=D+Kundan+Jewellery", "/settings",
                                  "/stock-turn", "/stock-turn?scope=KJ2+%2F+Branch+Dharampeth&status=reduce&status=&search=ring",
                                  "/stock-turn?group=Diamond+Jewellery&group=", "/stock-turn?view=brick&search=D+RING",
                                  "/settings/ideal-stock", "/ideal-stock",
                                  "/ideal-stock?scope=KJ2+%2F+Branch+Dharampeth&status=reduce&status=&search=ring",
                                  "/ideal-stock?group=Diamond+Jewellery&group=", "/seasonality", "/seasonality?group=Gold", "/recommendations?sort=money", "/recommendations/feed?sort=newest&offset=25", "/lookup", "/lookup?q=D+RING", "/lookup?q=DRN21585", "/lookup?q=zzqqxx",
                                  "/lookup?q=Kothari", "/sales?salesperson=K0057&branch=&group=", "/settings/festivals",
                                  "/recommendations?group=festival", "/recommendations?group=purchasing"])
def test_analytics_and_settings_pages_render(path):
    r = client.get(path)
    assert r.status_code == 200, r.text[-800:]
    assert "Traceback" not in r.text and "NaT" not in r.text


def test_forecast_settings_are_checked_before_saving():
    good = {"ifc_min_pcs_year": "100", "ifc_horizon_months": "3", "ifc_mix_months": "12",
            "ifc_mix_months_combined": "6", "ifc_min_cell_pcs": "3", "ifc_pick_tests": "24",
            "ifc_combined": "Diamond Half Set + Diamond Pendant Set", "ifc_low_cover_months": "3",
            "ifc_high_cover_months": "12"}
    for change, error in [({"ifc_low_cover_months": "12"}, "Low cover must be below high cover"),
                          ({"ifc_combined": "D TOPS"}, "two or more products"),
                          ({"ifc_combined": "D TOPS + NO SUCH THING"}, "no product called NO SUCH THING"),
                          ({"ifc_combined": "D TOPS + D RING, D RING + D BANGLE"}, "D RING is in two groups")]:
        r = client.post("/settings/rules/Forecast", data={**good, **change})
        assert error in r.text and "Saved:" not in r.text, r.text[-500:]


def test_settings_save_rule_and_row_then_revert():
    me = client
    with settings.app_engine().connect() as c:
        aged = c.execute(text("SELECT value FROM config.setting WHERE key = 'aged_days'")).scalar()
        # a plain salesperson, and the whole row kept so every column is put back afterwards
        person = c.execute(text("SELECT * FROM config.salesperson WHERE kind = 'salesperson' "
                                "ORDER BY sales_code LIMIT 1")).one()
    targets = {"overstock_days": "365", "understock_days": "60", "aged_days": "400",
               "max_offer_discount_pct": "15", "markdown_age_steps": "365, 730", "markdown_pct_steps": "5, 10, 15"}
    try:
        refused = anon.post("/settings/rules/Targets", data=targets, follow_redirects=False)  # not signed in: refused
        assert refused.status_code == 303 and refused.headers["location"].startswith("/login")
        r = me.post("/settings/rules/Targets", data=targets)
        assert r.status_code == 200 and "Saved: A piece is aged after" in r.text
        from kkj import rules as R
        with settings.app_engine().connect() as c:
            now = R.load(c)
        demand = [(r.key, v) for r in R.RULES if r.section == "Demand"
                  for v in (now[r.key] if r.kind == "list" and r.choices else [", ".join(map(str, now[r.key]))]
                            if r.kind == "list" else [now[r.key]])]
        form = {}
        for k, v in demand:
            form.setdefault(k, []).append(str(v))
        form["price_band_edges"] = ["100000, 50000"]
        bad = me.post("/settings/rules/Demand", data=form)
        assert "smallest to largest" in bad.text and "Saved:" not in bad.text
        assert "enter a value" in me.post("/settings/rules/Demand", data={}).text
        r = me.post(f"/settings/salesperson/{person.sales_code}",
                    data={"name": person.name, "kind": person.kind, "active": "on", "note": "pytest note"})
        assert r.status_code == 200 and "pytest note" in r.text
    finally:
        with settings.etl_engine().begin() as c:
            c.execute(text("UPDATE config.setting SET value = CAST(:v AS jsonb), updated_by = 'default' WHERE key = 'aged_days'"),
                      {"v": str(aged)})
            row = person._asdict()
            c.execute(text("UPDATE config.salesperson SET " + ", ".join(f"{k} = :{k}" for k in row if k != "sales_code")
                           + " WHERE sales_code = :sales_code"), row)
            c.execute(text("DELETE FROM config.change_log WHERE changed_by = 'pytest'"))


# ── sign-in ──────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("path", ["/recommendations", "/overview", "/settings", "/exports/transfers.xlsx",
                                  "/recommendations/12", "/account"])
def test_every_page_needs_sign_in(path):
    r = anon.get(path, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login?next=")
    assert anon.get("/login").status_code == 200 and anon.get("/static/app.css").status_code == 200


def test_htmx_request_without_session_is_sent_to_login():
    r = anon.get("/recommendations/feed", headers={"HX-Request": "true"})
    assert r.status_code == 401 and r.headers["HX-Redirect"] == "/login"


def test_wrong_password_is_generic_and_locks_after_five():
    _add_account("pytest_lock", PASSWORD)
    wrong = anon.post("/login", data={"username": "pytest_lock", "password": "nope-nope-nope"})
    unknown = anon.post("/login", data={"username": "pytest_nobody", "password": "nope-nope-nope"})
    assert wrong.status_code == unknown.status_code == 401
    assert "username or password is incorrect" in wrong.text and "username or password is incorrect" in unknown.text
    for _ in range(4):
        anon.post("/login", data={"username": "pytest_lock", "password": "nope-nope-nope"})
    locked = anon.post("/login", data={"username": "pytest_lock", "password": PASSWORD}, follow_redirects=False)
    assert locked.status_code == 401 and "Too many wrong attempts" in locked.text      # right password, still locked
    with settings.app_engine().connect() as c:
        reasons = c.execute(text("SELECT reason FROM auth.login_event WHERE username = 'pytest_lock' "
                                 "ORDER BY event_id")).scalars().all()
    assert reasons == ["bad_password"] * 5 + ["locked"]


def test_sign_in_returns_to_the_page_asked_for_but_never_off_site():
    r = TestClient(app).post("/login", data={"username": USER, "password": PASSWORD, "next": "/sales?group=x"},
                             follow_redirects=False)
    assert r.headers["location"] == "/sales?group=x"
    for bad in ["https://evil.example", "//evil.example", "/\\evil.example"]:
        r = TestClient(app).post("/login", data={"username": USER, "password": PASSWORD, "next": bad},
                                 follow_redirects=False)
        assert r.headers["location"] == "/recommendations"


def test_cookie_flags_headers_and_sign_out():
    c = TestClient(app)
    r = c.post("/login", data={"username": USER, "password": PASSWORD}, follow_redirects=False)
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie
    page = c.get("/overview")
    assert page.headers["cache-control"] == "no-store" and page.headers["x-frame-options"] == "DENY"
    assert "pytest" in page.text                                                     # display name in the top bar
    token = c.cookies[auth.COOKIE]
    c.post("/logout")
    assert auth.session_user(token) is None                                          # ended on the server too
    assert TestClient(app, cookies={auth.COOKIE: token}).get("/overview", follow_redirects=False).status_code == 303


def test_post_from_another_site_is_refused():
    r = client.post("/recommendations/1/comment", data={"note": "x"}, headers={"Origin": "http://evil.example"})
    assert r.status_code == 403


def test_change_password_signs_out_other_sessions():
    _add_account("pytest_pw", PASSWORD)
    a, b = TestClient(app), TestClient(app)
    for c in (a, b):
        c.post("/login", data={"username": "pytest_pw", "password": PASSWORD})
    assert "incorrect" in a.post("/account/password", data={"current": "wrong", "new": "x" * 12, "confirm": "x" * 12}).text
    assert "at least 8" in a.post("/account/password", data={"current": PASSWORD, "new": "short", "confirm": "short"}).text
    r = a.post("/account/password", data={"current": PASSWORD, "new": "a-new-password-1", "confirm": "a-new-password-1"})
    assert "Password changed" in r.text
    assert a.get("/overview", follow_redirects=False).status_code == 200            # this browser stays signed in
    assert b.get("/overview", follow_redirects=False).status_code == 303            # the other one is signed out
    assert TestClient(app).post("/login", data={"username": "pytest_pw", "password": "a-new-password-1"},
                                follow_redirects=False).status_code == 303


def test_users_tab_adds_resets_disables_and_forces_a_new_password():
    with settings.etl_engine().begin() as c:          # leftovers of an interrupted earlier run
        c.execute(text("DELETE FROM config.change_log WHERE table_name = 'user' AND row_key LIKE 'pytest%'"))
    r = client.get("/settings/users")
    assert r.status_code == 200 and 'id="users"' in r.text and "you</span>" in r.text
    assert "already exists" in client.post("/settings/users", data={"username": USER, "display_name": "x",
                                                                    "password": "longenough1"}).text
    assert "at least 8" in client.post("/settings/users", data={"username": "pytest_new", "display_name": "New Person",
                                                                "password": "short"}).text
    r = client.post("/settings/users", data={"username": "pytest_new", "display_name": "New  Person", "password": "temp-pass-1"})
    assert "Added New Person" in r.text
    with settings.app_engine().connect() as c:
        uid = c.execute(text("SELECT user_id FROM auth.app_user WHERE username = 'pytest_new'")).scalar()

    new = TestClient(app)                                        # first sign-in with the temporary password
    assert new.post("/login", data={"username": "pytest_new", "password": "temp-pass-1"},
                    follow_redirects=False).status_code == 303
    assert new.get("/overview", follow_redirects=False).headers["location"] == "/account"
    assert new.get("/recommendations/feed", headers={"HX-Request": "true"}).headers["HX-Redirect"] == "/account"
    assert "temporary password" in new.get("/account").text
    assert "different" in new.post("/account/password", data={"current": "temp-pass-1", "new": "temp-pass-1",
                                                              "confirm": "temp-pass-1"}).text
    new.post("/account/password", data={"current": "temp-pass-1", "new": "my-own-pass-1", "confirm": "my-own-pass-1"})
    assert new.get("/overview", follow_redirects=False).status_code == 200    # free to use the app now

    r = client.post(f"/settings/users/{uid}/password", data={"password": "temp-pass-2"})
    assert "Temporary password set" in r.text
    assert new.get("/overview", follow_redirects=False).status_code == 303    # reset signed them out
    client.post(f"/settings/users/{uid}/disable")
    assert "account is switched off" in TestClient(app).post("/login", data={"username": "pytest_new",
                                                                             "password": "temp-pass-2"}).text
    client.post(f"/settings/users/{uid}/enable")
    assert TestClient(app).post("/login", data={"username": "pytest_new", "password": "temp-pass-2"},
                                follow_redirects=False).status_code == 303
    with settings.app_engine().connect() as c:
        me = c.execute(text("SELECT user_id FROM auth.app_user WHERE username = :u"), {"u": USER}).scalar()
        logged = c.execute(text("SELECT count(*) FROM config.change_log WHERE table_name = 'user' "
                                "AND row_key = 'pytest_new'")).scalar()
    assert "your own account" in client.post(f"/settings/users/{me}/disable").text   # can't lock yourself out
    assert logged == 4
    with settings.etl_engine().begin() as c:
        c.execute(text("DELETE FROM config.change_log WHERE table_name = 'user' AND row_key LIKE 'pytest%'"))


def test_ideal_stock_values_and_fixed_ideals_save_validate_and_remove():
    try:
        assert "between 0 and 60" in client.post("/settings/ideal-stock", data={
            "param": "choice_months", "level": "product", "key": "D NOSE PIN", "value": "99"}).text
        assert "A, B or C" in client.post("/settings/ideal-stock", data={
            "param": "grade", "level": "product", "key": "D NOSE PIN", "value": "Z"}).text
        r = client.post("/settings/ideal-stock", data={"param": "choice_months", "level": "product", "key": "D NOSE PIN",
                                                        "value": "4", "note": "pytest"})
        assert "hold for choice 4 months" in r.text and "pytest" in r.text
        with settings.app_engine().connect() as c:
            assert c.execute(text("SELECT value FROM config.stock_param WHERE param = 'choice_months' AND level = 'product' "
                                  "AND key = 'D NOSE PIN'")).scalar() == "4"
        assert "needs a reason" in client.post("/settings/ideal-stock/override", data={
            "level": "group", "key": "18KT · D RING · 0.25–0.5ct", "branch": "KJ2 / Branch Dharampeth", "pcs": "5",
            "reason": " "}).text
        r = client.post("/settings/ideal-stock/override", data={"level": "group", "key": "18KT · D RING · 0.25–0.5ct",
                                                                "branch": "KJ2 / Branch Dharampeth", "pcs": "5",
                                                                "reason": "pytest display"})
        assert "ideal fixed at 5" in r.text and "pytest display" in r.text
        r = client.post("/settings/ideal-stock/override", data={"level": "product", "key": "D NOSE PIN", "branch": "*",
                                                                "pcs": "120", "reason": "pytest product"})
        assert "split by the calculated ideals" in r.text and "All branches" in r.text
        for lv, k, br in (("group", "18KT · D RING · 0.25–0.5ct", "KJ2 / Branch Dharampeth"), ("product", "D NOSE PIN", "*")):
            assert "Removed" in client.post("/settings/ideal-stock/override", data={
                "level": lv, "key": k, "branch": br, "delete": "1"}).text
        assert "Removed" in client.post("/settings/ideal-stock", data={
            "param": "choice_months", "level": "product", "key": "D NOSE PIN", "delete": "1"}).text
    finally:
        with settings.etl_engine().begin() as c:
            c.execute(text("DELETE FROM config.stock_param WHERE updated_by = 'pytest' OR note = 'pytest'"))
            c.execute(text("DELETE FROM config.ideal_stock_override WHERE updated_by = 'pytest' OR reason LIKE 'pytest%'"))
            c.execute(text("DELETE FROM config.change_log WHERE table_name IN ('stock_param', 'ideal_stock_override') "
                           "AND changed_by = 'pytest'"))
        _reapply_fixes()


def _reapply_fixes():
    """Put brain.ideal_stock back in line with config.ideal_stock_override after a test removed its fixes directly."""
    from kkj import rules as rules_mod
    from kkj.brain import fixes
    with settings.etl_engine().begin() as c:
        fixes.apply_now(c, rules_mod.load(c))


def test_a_product_shows_what_its_branches_held_and_would_sell_at_the_suggestion():
    r = client.get("/ideal-stock/group", params={"g": "D RING", "level": "product"})
    t = r.text.lower()
    assert r.status_code == 200 and "held, 12m avg" in t and "sales at suggested" in t


def test_changing_ideals_in_place_saves_applies_and_resets():
    group = "18KT · D RING · 0.25–0.5ct"
    try:
        r = client.get("/ideal-stock/group", params={"g": group})
        assert r.status_code == 200 and "By branch" in r.text and "Suggested" in r.text
        with settings.app_engine().connect() as c:
            branch, calc = c.execute(text("""SELECT scope, calc_pcs FROM brain.ideal_stock WHERE brick_group = :g
                AND scope <> 'Company' AND as_of = (SELECT max(as_of) FROM brain.ideal_stock) ORDER BY calc_pcs DESC LIMIT 1"""),
                {"g": group}).one()
        calc = int(calc)
        form = {"level": "group", "key": [group], "branch": [branch], "orig": [str(calc)], "pcs": [str(calc + 7)],
                "back": "/ideal-stock/group?g=x"}
        assert "Enter a reason" in client.post("/ideal-stock/save", data={**form, "reason": ""}).text
        assert "No changes to save" in client.post("/ideal-stock/save", data={**form, "pcs": [str(calc)], "reason": "x"}).text
        r = client.post("/ideal-stock/save", data={**form, "reason": "pytest bridal"})
        assert r.headers["HX-Redirect"].startswith("/ideal-stock/group?") and "Saved+1+change" in r.headers["HX-Redirect"]
        with settings.app_engine().connect() as c:
            row = c.execute(text("SELECT review_on, calc_at_fix, pcs FROM config.ideal_stock_override WHERE key = :k AND branch = :b"),
                            {"k": group, "b": branch}).one()
            assert row.review_on is not None and row.calc_at_fix is not None and row.pcs == calc + 7
            used = c.execute(text("""SELECT ideal_pcs, ideal_from FROM brain.ideal_stock WHERE brick_group = :g AND scope = :b
                                     AND as_of = (SELECT max(as_of) FROM brain.ideal_stock)"""), {"g": group, "b": branch}).one()
            assert used.ideal_pcs == calc + 7 and used.ideal_from == "override"        # applied straight away
            rec = c.execute(text("SELECT action_id FROM brain.action WHERE kind LIKE 'turn_%' AND status = 'open' LIMIT 1")).scalar()
        page = client.get("/ideal-stock/group", params={"g": group}).text
        assert "pytest bridal" in page and "reset" in page
        assert "pytest bridal" in client.get("/ideal-stock").text                       # listed under Your numbers
        if rec:
            assert "Ideal by branch" in client.get(f"/recommendations/{rec}").text
        r = client.post("/ideal-stock/reset", data={"reset_level": "group", "reset_key": group, "reset_branch": branch,
                                                    "back": "//evil.example"})
        assert r.headers["HX-Redirect"].startswith("/ideal-stock?") and "Reset+" in r.headers["HX-Redirect"]
        with settings.app_engine().connect() as c:
            assert c.execute(text("""SELECT ideal_pcs FROM brain.ideal_stock WHERE brick_group = :g AND scope = :b
                                     AND as_of = (SELECT max(as_of) FROM brain.ideal_stock)"""), {"g": group, "b": branch}).scalar() == calc
        assert anon.post("/ideal-stock/save", data={**form, "reason": "x"},
                         follow_redirects=False).status_code in (303, 401, 403)
    finally:
        with settings.etl_engine().begin() as c:
            c.execute(text("DELETE FROM config.ideal_stock_override WHERE reason LIKE 'pytest%' OR updated_by = 'pytest'"))
            c.execute(text("DELETE FROM config.change_log WHERE table_name = 'ideal_stock_override' AND changed_by = 'pytest'"))
        _reapply_fixes()


def test_data_quality_shows_the_audit_and_its_workbook():
    r = client.get("/checks")
    assert r.status_code == 200 and "Accuracy audit" in r.text
    with settings.app_engine().connect() as c:
        has_audit = c.execute(text("SELECT count(*) FROM brain.audit_run")).scalar() > 0
    if has_audit:
        x = client.get("/checks/audit.xlsx")
        assert x.status_code == 200 and x.content[:2] == b"PK"


def test_data_notice_appears_on_every_page_when_set():
    from kkj import notice
    with settings.app_engine().connect() as c:
        before = notice.get(c)
    try:
        with settings.app_engine().begin() as c:
            notice.set_notice(c, "pytest notice text", "pytest")
        assert "pytest notice text" in client.get("/overview").text
        with settings.app_engine().begin() as c:
            notice.clear(c, "pytest")
        assert "Data notice" not in client.get("/overview").text
    finally:
        with settings.app_engine().begin() as c:
            if before:
                notice.set_notice(c, before["text"], "restored")
            else:
                notice.clear(c, "restored")


def test_festival_date_save_and_remove():
    try:
        r = client.post("/settings/festivals", data={"name": "pytest fest", "day": "2027-01-15", "note": "pytest"})
        assert "Saved pytest fest" in r.text and "pytest fest" in r.text
        assert "Enter a festival name" in client.post("/settings/festivals", data={"name": "", "day": ""}).text
        r = client.post("/settings/festivals", data={"name": "pytest fest", "day": "2027-01-15", "delete": "1"})
        assert "Removed pytest fest" in r.text
    finally:
        with settings.etl_engine().begin() as c:
            c.execute(text("DELETE FROM config.festival WHERE name = 'pytest fest'"))
            c.execute(text("DELETE FROM config.change_log WHERE table_name = 'festival' AND changed_by = 'pytest'"))


def test_lookup_finds_a_piece_and_a_product():
    r = client.get("/lookup", params={"q": "DRN21585"})
    assert "Piece DRN21585" in r.text and "Where it has been" in r.text
    assert "Stock by branch" in client.get("/lookup", params={"q": "D RING"}).text
    assert "Nothing found" in client.get("/lookup", params={"q": "zzqqxx"}).text
    assert ">nan<" not in client.get("/recommendations").text


def test_stock_turn_shows_its_table_when_calculated():
    with settings.app_engine().connect() as c:
        calculated = c.execute(text("SELECT count(*) FROM brain.brick_turn")).scalar() > 0
    r = client.get("/stock-turn")
    if calculated:
        assert "Not calculated yet" not in r.text and "Brick groups" in r.text


@pytest.mark.parametrize("path", ["/recommendations", "/overview", "/inventory", "/sales", "/stock-turn", "/seasonality",
                                  "/insights", "/checks", "/settings", "/lookup?q=D+TOPS"])
def test_no_missing_value_leaks_onto_pages(path):
    import re
    html = re.sub(r'id="brief".*?<!-- /brief -->', "", client.get(path).text, flags=re.S)  # AI-written prose
    page = re.sub("<[^>]+>", " ", html)
    assert not re.search(r"(?<![A-Za-z])(nan|NaN|NaT|None)(?![A-Za-z])", page), path


def test_salespeople_scorecard_and_person_page():
    r = client.get("/salespeople?start=2026-04-01&show=all")
    assert r.status_code == 200 and "Traceback" not in r.text
    assert "Scorecard" in r.text and "vs colleagues" in r.text
    import re
    code = re.search(r'href="/salespeople/([^"?]+)\?', r.text).group(1)
    p = client.get(f"/salespeople/{code}?start=2026-04-01")
    assert p.status_code == 200 and "At the same branch" in p.text and "nan" not in p.text.lower().split("</script>")[-1]
    assert client.get("/salespeople/NOSUCHCODE").status_code == 404


def test_sets_on_inventory_and_sales():
    inv = client.get("/inventory")
    assert inv.status_code == 200 and "Sets in stock" in inv.text and "Broken sets" in inv.text
    sales = client.get("/sales?start=2026-04-01")
    assert sales.status_code == 200 and "Sold whole or split" in sales.text
    assert client.get("/recommendations?group=sets").status_code == 200


def test_stale_approvals_bills_to_check_and_outcomes():
    inv = client.get("/inventory?approval_days=90")
    assert inv.status_code == 200 and ("Stale approvals" in inv.text or "No piece has been out on approval" in inv.text)
    chk = client.get("/checks")
    assert chk.status_code == 200 and "Bills to check" in chk.text
    out = client.get("/recommendations/outcomes")
    assert out.status_code == 200 and "Outcomes" in out.text
    assert "Ideal stock: followed?" in out.text and "By branch" in out.text and "Largest gaps" in out.text
    first = client.get("/recommendations/outcomes", params={"start": "2026-11-12"})
    assert first.status_code == 200 and 'value="2026-11-12" selected' in first.text


def test_switched_off_pages_vanish(monkeypatch):
    monkeypatch.setenv("FEATURE_SALESPEOPLE", "off")
    assert client.get("/salespeople").status_code == 404
    page = client.get("/overview").text
    assert 'href="/salespeople"' not in page
    monkeypatch.setenv("FEATURE_SALESPEOPLE", "on")
    assert 'href="/salespeople"' in client.get("/overview").text


def test_ai_pages_render_without_calling_the_api(monkeypatch):
    monkeypatch.setenv("FEATURE_AI_ASK", "on")
    monkeypatch.setenv("FEATURE_AI_BRIEF", "on")
    monkeypatch.setenv("FEATURE_AI_REVIEW", "on")
    monkeypatch.setenv("FEATURE_AI_SEASON", "on")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    recs = client.get("/recommendations").text
    assert "sw-ask-fab" in recs and 'id="ask-panel"' in recs        # the Ask side panel is on every page
    assert 'id="brief"' in recs and "Weekly brief" in recs           # the brief is a card on Recommendations
    assert "AI second look" in recs
    panel = client.get("/ask/panel")
    assert panel.status_code == 200 and "New chat" in panel.text and "ask-tools" in panel.text
    assert client.get("/brief", follow_redirects=False).headers["location"].startswith("/recommendations")
    assert "Season notes" in client.get("/seasonality").text
    assert client.get("/ask/q/999999999").status_code == 404
    monkeypatch.setenv("FEATURE_AI_ASK", "off")
    assert client.get("/ask/panel").status_code == 404
    assert "sw-ask-fab" not in client.get("/overview").text


def test_chats_belong_to_one_account():
    """A conversation is only visible to the account that started it, even with the same display name."""
    from kkj.ai import ask
    with settings.etl_engine().begin() as c:
        cid = c.execute(text("INSERT INTO ai.conversation (started_by, user_id, title) VALUES ('pytest', -99, 'other') "
                             "RETURNING conversation_id")).scalar()
        qid = c.execute(text("INSERT INTO ai.question (asked_by, user_id, question, conversation_id, status, answer_md) "
                             "VALUES ('pytest', -99, 'secret?', :c, 'done', 'secret answer') RETURNING question_id"), {"c": cid}).scalar()
    try:
        assert ask.get(qid, -99)["answer_md"] == "secret answer"
        assert client.get(f"/ask/q/{qid}").status_code == 404                  # same display name, different account
        assert "secret answer" not in client.get(f"/ask/panel?c={cid}").text
    finally:
        with settings.etl_engine().begin() as c:
            c.execute(text("DELETE FROM ai.question WHERE question_id = :q"), {"q": qid})
            c.execute(text("DELETE FROM ai.conversation WHERE conversation_id = :c"), {"c": cid})


def test_business_notes_add_for_all_edit_for_admins():
    from kkj.ai import notes
    _set_role(USER, "manager")
    r = client.post("/settings/notes", data={"note": "pytest note: Test showroom is a franchise window."})
    assert r.status_code == 200 and "pytest note" in r.text
    nid = int(notes.active().query("note.str.startswith('pytest note')", engine="python")["note_id"].iloc[-1])
    try:
        assert "pytest note" in (notes.prompt_block() or "")
        denied = client.post(f"/settings/notes/{nid}", data={"verb": "remove"})
        assert "Ask an admin" in denied.text and nid in set(notes.active()["note_id"])
        _set_role(USER, "admin")
        client.post(f"/settings/notes/{nid}", data={"verb": "remove"})
        assert nid not in set(notes.active()["note_id"])
    finally:
        _set_role(USER, "admin")
        with settings.etl_engine().begin() as c:
            c.execute(text("DELETE FROM config.business_note WHERE note LIKE 'pytest note%'"))
            c.execute(text("DELETE FROM config.change_log WHERE table_name = 'business_note' AND changed_by = 'pytest'"))


def test_daily_question_limit_stops_before_any_ai_call(monkeypatch):
    monkeypatch.setenv("FEATURE_AI_ASK", "on")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("AI_DAILY_QUESTIONS_PER_USER", "1")
    with settings.etl_engine().begin() as c:
        uid = c.execute(text("SELECT user_id FROM auth.app_user WHERE username = :u"), {"u": USER}).scalar()
        cid = c.execute(text("INSERT INTO ai.conversation (started_by, user_id, title) VALUES ('pytest', :u, 'limit') "
                             "RETURNING conversation_id"), {"u": uid}).scalar()
        c.execute(text("INSERT INTO ai.question (asked_by, user_id, question, conversation_id, status) "
                       "VALUES ('pytest', :u, 'earlier today', :c, 'done')"), {"u": uid, "c": cid})
    try:
        r = client.post("/ask", data={"question": "How much stock do we hold?"})
        assert "daily limit" in r.text
        with settings.app_engine().connect() as c:
            n = c.execute(text("SELECT count(*) FROM ai.question WHERE user_id = :u"), {"u": uid}).scalar()
        assert n == 1                                                   # refused before recording or calling the API
    finally:
        with settings.etl_engine().begin() as c:
            c.execute(text("DELETE FROM ai.question WHERE user_id = :u"), {"u": uid})
            c.execute(text("DELETE FROM ai.conversation WHERE user_id = :u"), {"u": uid})


def test_ai_usage_is_for_admins_only():
    _set_role(USER, "manager")
    try:
        assert "AI usage" not in client.get("/settings/ai-usage").text      # refused (Settings is for admins)
    finally:
        _set_role(USER, "admin")
    assert "AI usage" in client.get("/settings/ai-usage").text


def test_roles_are_enforced_by_the_server():
    """A viewer changes nothing and doesn't see Settings; a manager acts on recommendations but can't change settings."""
    action = None
    with settings.app_engine().connect() as c:
        action = c.execute(text("SELECT action_id FROM brain.action ORDER BY action_id LIMIT 1")).scalar()
    _set_role(USER, "viewer")
    try:
        page = client.get("/recommendations").text
        assert 'hx-post="/recommendations/' not in page and 'href="/settings"' not in page and "Viewer" in page
        r = client.post(f"/recommendations/{action}/approve", headers={"hx-request": "true"})
        assert r.status_code == 403 and "Viewer" in r.text
        assert "Not available for your role" in client.get("/settings").text
        assert client.post("/settings/rules/Targets", headers={"hx-request": "true"}).status_code == 403
        _set_role(USER, "manager")
        assert 'hx-post="/recommendations/' in client.get("/recommendations").text
        assert client.post("/settings/users", data={"username": "pytest-x", "display_name": "x", "password": "long-enough-1"},
                           headers={"hx-request": "true"}).status_code == 403
    finally:
        _set_role(USER, "admin")


def test_role_rules():
    from kkj.web import roles
    assert roles.required("POST", "/recommendations/12/approve") == "manager"
    assert roles.required("POST", "/settings/festivals") == "admin"
    assert roles.required("POST", "/something/new") == "admin"          # unlisted changes need an admin
    assert roles.required("GET", "/inventory") is None
    assert roles.required("POST", "/ask") == "viewer"
    assert roles.required("POST", "/ask/q/5/note/0") == "manager"
    assert roles.at_least("admin", "manager") and not roles.at_least("viewer", "manager")


def test_more_switches(monkeypatch):
    monkeypatch.setenv("FEATURE_LOOKUP", "off")
    monkeypatch.setenv("FEATURE_EXPORTS", "off")
    page = client.get("/inventory").text
    assert 'action="/lookup"' not in page and 'href="/lookup?q=' not in page    # no search box, barcodes as plain text
    assert client.get("/lookup?q=D+RING").status_code == 404
    assert client.get("/exports/buying.xlsx").status_code == 404
    assert "/exports/" not in client.get("/recommendations").text
    monkeypatch.setenv("FEATURE_INVENTORY", "off")
    assert client.get("/inventory").status_code == 404 and 'href="/inventory"' not in client.get("/overview").text


def test_deleting_a_chat_deletes_its_business_notes(monkeypatch):
    from kkj.ai import notes
    monkeypatch.setenv("FEATURE_AI_ASK", "on")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    with settings.etl_engine().begin() as c:
        uid = c.execute(text("SELECT user_id FROM auth.app_user WHERE username = :u"), {"u": USER}).scalar()
        mine = c.execute(text("INSERT INTO ai.conversation (started_by, user_id, title) VALUES ('pytest', :u, 'mine') "
                              "RETURNING conversation_id"), {"u": uid}).scalar()
        c.execute(text("INSERT INTO ai.question (asked_by, user_id, question, conversation_id, status, answer_md) "
                       "VALUES ('pytest', :u, 'q', :c, 'done', 'a')"), {"u": uid, "c": mine})
        other = c.execute(text("INSERT INTO ai.conversation (started_by, user_id, title) VALUES ('pytest', -98, 'theirs') "
                               "RETURNING conversation_id")).scalar()
    from_chat = notes.add("pytest note: from this chat.", "pytest", source="chat", conversation_id=mine)
    unrelated = notes.add("pytest note: added in Settings.", "pytest")
    try:
        panel = client.get(f"/ask/panel?c={mine}").text
        assert "The 1 business note saved from it will be deleted as well" in panel
        r = client.post(f"/ask/c/{mine}/delete")
        assert r.status_code == 200 and "1 business note saved from it was deleted too" in r.text
        active = set(notes.active()["note_id"])
        assert from_chat not in active and unrelated in active
        with settings.app_engine().connect() as c:
            assert c.execute(text("SELECT count(*) FROM ai.question WHERE conversation_id = :c"), {"c": mine}).scalar() == 0
        assert client.post(f"/ask/c/{other}/delete").status_code == 404        # not my chat
    finally:
        with settings.etl_engine().begin() as c:
            c.execute(text("DELETE FROM ai.question WHERE conversation_id IN (:a, :b)"), {"a": mine, "b": other})
            c.execute(text("DELETE FROM ai.conversation WHERE conversation_id IN (:a, :b)"), {"a": mine, "b": other})
            c.execute(text("DELETE FROM config.business_note WHERE note LIKE 'pytest note%'"))
            c.execute(text("DELETE FROM config.change_log WHERE table_name = 'business_note' AND changed_by = 'pytest'"))


def test_markdown_schedule_must_fit_together():
    r = client.post("/settings/rules/Targets", data={
        "overstock_days": "365", "understock_days": "60", "aged_days": "365", "max_offer_discount_pct": "15",
        "markdown_age_steps": "365, 730", "markdown_pct_steps": "5, 10"}, headers={"hx-request": "true"})
    assert "one more than there are age steps" in r.text


# ── audit section ────────────────────────────────────────────────────────────
@pytest.mark.parametrize("path", ["/audit", "/audit?status=REVIEW", "/audit?status=FAIL&metric=Reorder+point",
                                  "/audit?branch=KJ2+%2F+Branch+Dharampeth&product=RING", "/audit/history",
                                  "/audit/history?a=1&b=1",
                                  "/audit/product?branch=KJ2+%2F+Branch+Dharampeth&product=D+RING"])
def test_audit_pages_render(path):
    r = client.get(path)
    assert r.status_code == 200, r.text[-800:]
    assert "Traceback" not in r.text and "NaT" not in r.text


def test_audit_run_needs_a_manager_and_sign_in():
    r = anon.post("/audit/run", data={"branch": "", "product": ""}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login")


def test_stock_categories_lists_labels_not_in_business_studio():
    page = client.get("/stock-categories").text
    assert "Not in Business Studio" in page and "PUK0506" in page
