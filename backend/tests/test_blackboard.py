"""Add and update courses from Blackboard Learn: password sign-in, the REST proxy, bundle -> exports -> ingest.

Runs against tests/fixtures/mock_blackboard.py. collect() does in Python what the browser does
(frontend/src/blackboard/pull.ts), through SPARK's proxy, so the whole chain is covered here.
"""
import io
import json

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from adapters.bb_ultra.parser import read_bb_table
from spark_api.main import create_app
from spark_api.services import blackboard as B
from tests.conftest import as_user
from tests.fixtures import mock_blackboard as M

BASE = "https://bb.test"
WHO = as_user("noaccess")          # an instructor with no courses yet
P = "/learn/api/public"


def _app(settings, sso=False):
    settings.bb_root = None
    app = create_app(settings, start_poller=False)
    mock = M.make_app(sso=sso)
    app.state.bb_http = lambda: TestClient(mock, base_url=BASE)
    app.state.mock_bb = mock
    return TestClient(app)


@pytest.fixture()
def spark(settings):
    return _app(settings)


@pytest.fixture()
def signed_in(spark):
    assert spark.put("/api/blackboard/settings", headers=WHO, json={"url": BASE + "/ultra/course"}).status_code == 200
    r = spark.post("/api/blackboard/login", headers=WHO, json={"username": "prof", "password": "secret"})
    assert r.status_code == 200, r.text
    return spark


def get(c, path):
    r = c.get("/api/blackboard/proxy", headers=WHO, params={"path": path})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == 200, body
    return body["body"]


def every(c, path):
    out = []
    while path:
        b = get(c, path)
        out += b.get("results", [])
        path = (b.get("paging") or {}).get("nextPage")
    return out


def collect(c, key):
    course = get(c, f"{P}/v3/courses/{key}")
    cid = course["id"]
    cols = every(c, f"{P}/v2/courses/{cid}/gradebook/columns")
    return {
        "course": course,
        "children": every(c, f"{P}/v1/courses/{cid}/children?expand=childCourse"),
        "memberships": every(c, f"{P}/v1/courses/{cid}/users?expand=user"),
        "categories": every(c, f"{P}/v1/courses/{cid}/gradebook/categories"),
        "columns": cols,
        "grades": {col["id"]: every(c, f"{P}/v2/courses/{cid}/gradebook/columns/{col['id']}/users") for col in cols},
        "attempts": {col["id"]: every(c, f"{P}/v2/courses/{cid}/gradebook/columns/{col['id']}/attempts")
                     for col in cols if col["grading"]["type"] == "Attempts"},
    }


# ------------------------------------------------------------------ settings
@pytest.mark.parametrize("raw,want", [
    ("https://learn.school.edu/ultra/courses/_1_1/outline", "https://learn.school.edu"),
    ("learn.school.edu", "https://learn.school.edu"),
    ("HTTPS://Learn.School.edu:8443/", "https://learn.school.edu:8443"),
    ("http://127.0.0.1:9100", "http://127.0.0.1:9100"),
    ("", ""),
])
def test_normalize_url(raw, want):
    assert B.normalize_url(raw) == want


@pytest.mark.parametrize("raw", ["http://learn.school.edu", "ftp://x.edu", "https://"])
def test_normalize_url_rejects(raw):
    with pytest.raises(B.BlackboardError):
        B.normalize_url(raw)


def test_settings_default_and_save(spark, settings):
    r = spark.get("/api/blackboard/settings", headers=WHO).json()
    assert r["url"] == "" and r["connected"] is False
    r = spark.put("/api/blackboard/settings", headers=WHO, json={"url": "learn.school.edu/ultra"}).json()
    assert r["url"] == "https://learn.school.edu"
    bad = spark.put("/api/blackboard/settings", headers=WHO, json={"url": "http://learn.school.edu"})
    assert bad.status_code == 400 and bad.json()["reason"] == "bad_url"
    # other users have their own setting
    assert spark.get("/api/blackboard/settings", headers=as_user("instructor")).json()["url"] == ""


def test_env_default_url(settings):
    settings.bb_url = "learn.school.edu"
    c = _app(settings)
    assert c.get("/api/blackboard/settings", headers=WHO).json()["url"] == "https://learn.school.edu"


# ------------------------------------------------------------------ sign-in
def test_password_sign_in_stores_session_not_password(signed_in, settings):
    s = signed_in.get("/api/blackboard/settings", headers=WHO).json()
    assert s["connected"] and s["user"]["user_name"] == "prof" and s["user"]["name"] == "Pat Prof"
    files = list((settings.data_dir / "blackboard_sessions").glob("*.json"))
    assert len(files) == 1
    text = files[0].read_text()
    assert "secret" not in text and "BbRouter" in text
    assert oct(files[0].stat().st_mode & 0o777) == "0o600"
    # sign out forgets the session
    assert signed_in.post("/api/blackboard/logout", headers=WHO).json()["connected"] is False
    assert not list((settings.data_dir / "blackboard_sessions").glob("*.json"))


def test_wrong_password(spark):
    spark.put("/api/blackboard/settings", headers=WHO, json={"url": BASE})
    r = spark.post("/api/blackboard/login", headers=WHO, json={"username": "prof", "password": "nope"})
    assert r.status_code == 401 and r.json()["reason"] == "bad_credentials"
    assert spark.get("/api/blackboard/settings", headers=WHO).json()["connected"] is False


def test_sso_site_points_to_browser_sign_in(settings):
    c = _app(settings, sso=True)
    c.put("/api/blackboard/settings", headers=WHO, json={"url": BASE})
    r = c.post("/api/blackboard/login", headers=WHO, json={"username": "prof", "password": "secret"})
    assert r.status_code == 400 and r.json()["reason"] == "sso"


def test_sign_in_needs_an_address(spark):
    r = spark.post("/api/blackboard/login", headers=WHO, json={"username": "prof", "password": "secret"})
    assert r.json()["reason"] == "bad_url"


def test_changing_site_signs_out(signed_in):
    r = signed_in.put("/api/blackboard/settings", headers=WHO, json={"url": "https://other.test"}).json()
    assert r["connected"] is False


# ------------------------------------------------------------------ proxy
def test_proxy_requires_sign_in(spark):
    r = spark.get("/api/blackboard/proxy", headers=WHO, params={"path": f"{P}/v1/users/me"})
    assert r.status_code == 401 and r.json()["reason"] == "not_connected"


@pytest.mark.parametrize("path", ["/webapps/login/", f"{P}/v1/../../webapps/x", "https://evil.test/learn/api/public/v1/x",
                                  "//evil.test/learn/api/public/v1/users", f"{P}/v1/users me",
                                  f"{P}/v1/users/%2e%2e/%2E%2E/webapps", f"{P}/v1/users%2Fme"])
def test_proxy_only_reads_rest_api(signed_in, path):
    r = signed_in.get("/api/blackboard/proxy", headers=WHO, params={"path": path})
    assert r.status_code == 400 and r.json()["reason"] == "bad_path"


def test_proxy_session_expired(signed_in):
    signed_in.app.state.mock_bb.state.sessions.clear()          # Blackboard logged the session out
    r = signed_in.get("/api/blackboard/proxy", headers=WHO, params={"path": f"{P}/v1/users/me"})
    assert r.status_code == 401 and r.json()["reason"] == "session_expired"
    assert signed_in.get("/api/blackboard/settings", headers=WHO).json()["connected"] is False


def test_course_list_through_proxy(signed_in):
    me = get(signed_in, f"{P}/v1/users/me")
    rows = every(signed_in, f"{P}/v1/users/{me['id']}/courses?expand=course")
    assert len(rows) == 5          # paging followed (page size 3)


# ------------------------------------------------------------------ bundle -> exports
def test_build_exports_shapes(signed_in):
    ex = B.build_exports(collect(signed_in, "_100_1"), "America/New_York")
    gb = read_bb_table(_tmp(ex.gradebook_csv))
    assert ex.course_code == "202620-MOCK-CS201" and ex.students == 8 and ex.items == 6
    assert set(gb["Child Course ID"]) == {"202620-MOCK-CS201-A", "202620-MOCK-CS201-B"}
    hdr = [h for h in gb.columns if h.startswith("Homework 1 ")][0]
    assert hdr == "Homework 1 [Total Pts: 20 Score] |701"
    assert "Final Grade [Total Pts: up to 90 Percentage] |720" in gb.columns
    assert "Overall Grade [Total Pts: up to 90 Letter] |721" in gb.columns
    hw3 = [h for h in gb.columns if h.startswith("Homework 3 ")][0]
    assert (gb[hw3] == "Needs Grading").sum() == 1
    # due dates in the browser's time zone, categories from the gradebook
    m = ex.manifest.set_index("ASSIGNMENT_NAME")
    assert m.loc["Homework 1", "DUE_AT"] == "2027-01-18 18:59:00"           # 23:59 UTC = 18:59 New York
    assert m.loc["Participation", "GRADE_CATEGORY"] == "Participation" and m.loc["Participation", "DUE_AT"] == ""
    hist = read_bb_table(_tmp(ex.history_csv))
    assert set(hist["Last Edited by: Role"]) == {"S"} and (hist["Submission Attempt Number"] == "2").any()


def test_build_exports_rejects_empty():
    with pytest.raises(B.BlackboardError):
        B.build_exports({"course": {"id": "_1_1", "courseId": "X1"}, "memberships": []})
    with pytest.raises(B.BlackboardError):
        B.build_exports({"nope": 1})


def _tmp(text, _n=[0]):
    import tempfile
    from pathlib import Path
    _n[0] += 1
    p = Path(tempfile.mkdtemp()) / f"f{_n[0]}.csv"
    p.write_text(text)
    return p


# ------------------------------------------------------------------ add and update
def _post(c, url, bundle, **extra):
    return c.post(url, headers=WHO, content=json.dumps({"bundle": bundle, "tz": "America/New_York", "via": "password",
                                                        **extra}))


def test_add_course_from_blackboard(signed_in, settings):
    r = _post(signed_in, "/api/blackboard/courses", collect(signed_in, "_100_1"))
    out = r.json()
    assert r.status_code == 200 and out["ok"], out
    cid = out["course_id"]
    assert cid == "bb:202620-MOCK-CS201" and out["run"]["status"] == "succeeded"
    rep = out["run"]["report"]
    assert rep["students"] == 8 and sorted(rep["sections"]) == ["A", "B"]
    assert rep["due_dates_manifest"] == 4 and rep["late"] > 0 and rep["needs_grading_excluded"] == 1
    assert rep["current_grade_source"] == "configured_column"
    assert "Homework 5" in rep["items_not_yet_active"]
    assert out["blackboard"]["via"] == "password"
    courses = signed_in.get("/api/courses", headers=WHO).json()["courses"]
    assert [c["name"] for c in courses] == ["CS 201 Data Structures (mock)"]
    link = signed_in.get(f"/api/courses/{cid}/blackboard", headers=WHO).json()
    assert link["bb_course_pk"] == "_100_1" and link["bb_url"] == BASE
    inbox = settings.data_dir / "inbox" / "SPARK" / "202620-MOCK-CS201"
    assert (inbox / "manifest" / "assignments.csv").is_file()
    roster = signed_in.get(f"/api/courses/{cid}/students", headers=WHO).json()
    rows = roster["students"] if isinstance(roster, dict) else roster
    assert len(rows) == 8
    # categories came from the manifest, including the manually graded item
    stu = signed_in.get(f"/api/courses/{cid}/students/mock01", headers=WHO).json()
    cats = {a["ASSIGNMENT"]: a["ASSIGNMENT_GROUP_ID"] for a in stu["assignments"]}
    assert cats["Participation"] == "Participation" and cats["Homework 1"] == "Homework"
    # adding it twice is refused
    again = _post(signed_in, "/api/blackboard/courses", collect(signed_in, "_100_1")).json()
    assert again["ok"] is False


def test_update_course_from_blackboard(signed_in):
    cid = _post(signed_in, "/api/blackboard/courses", collect(signed_in, "_100_1")).json()["course_id"]
    r = _post(signed_in, f"/api/courses/{cid}/blackboard", collect(signed_in, "courseId%3A202620-MOCK-CS201"), via="bridge")
    out = r.json()
    assert r.status_code == 200 and out["ok"], out
    assert out["run"]["status"] in ("succeeded", "skipped")
    # the wrong Blackboard course is refused
    wrong = collect(signed_in, "_100_1")
    wrong["course"] = {**wrong["course"], "id": "_200_1", "courseId": "202620-MOCK-CS999"}
    r = _post(signed_in, f"/api/courses/{cid}/blackboard", wrong)
    assert r.status_code == 409 and r.json()["reason"] == "wrong_course"
    # someone without access can't update it
    r = signed_in.post(f"/api/courses/{cid}/blackboard", headers=as_user("instructor"),
                       content=json.dumps({"bundle": collect(signed_in, "_100_1")}))
    assert r.status_code == 404


def test_update_uploaded_course_matches_by_course_id(signed_in):
    """A course first added by uploading exports has no link yet: it matches on the course ID."""
    ex = B.build_exports(collect(signed_in, "_100_1"), "UTC")
    files = [("files", ("gb.csv", ex.gradebook_csv.encode(), "text/csv")),
             ("files", ("gh.csv", ex.history_csv.encode(), "text/csv"))]
    up = signed_in.post("/api/uploads/courses", headers=WHO, data={"dry_run": "false"}, files=files).json()
    assert up["ok"], up
    cid = up["course_id"]
    assert signed_in.get(f"/api/courses/{cid}/blackboard", headers=WHO).json()["bb_course_pk"] is None
    out = _post(signed_in, f"/api/courses/{cid}/blackboard", collect(signed_in, "_100_1")).json()
    assert out["ok"], out
    assert signed_in.get(f"/api/courses/{cid}/blackboard", headers=WHO).json()["bb_course_pk"] == "_100_1"


def test_bad_bundle(signed_in):
    r = signed_in.post("/api/blackboard/courses", headers=WHO, content=b"not json")
    assert r.status_code == 400
    r = _post(signed_in, "/api/blackboard/courses", {"course": {"id": "_1_1", "courseId": "X1"}})
    assert r.status_code == 400 and r.json()["reason"] == "bad_bundle"
