"""A tiny stand-in for a Blackboard Learn site, for tests and for trying the import by hand.

Learn's login form (/webapps/login/, username "prof", password "secret") and the read-only
REST endpoints SPARK uses, over one merged course with two sections and synthetic students.
With sso=True the login page redirects to another host, like a school's single sign-on.

Run it on its own (then set the Blackboard address in SPARK to http://127.0.0.1:9100):

    cd backend && python -m tests.fixtures.mock_blackboard        # add --sso for an SSO site
"""
from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

USER, PASSWORD = "prof", "secret"
COURSE = {"id": "_100_1", "courseId": "202620-MOCK-CS201", "name": "CS 201 Data Structures (mock)",
          "hasChildren": True}
CHILDREN = [{"id": "_101_1", "courseId": "202620-MOCK-CS201-A", "name": "Section A", "parentId": "_100_1"},
            {"id": "_102_1", "courseId": "202620-MOCK-CS201-B", "name": "Section B", "parentId": "_100_1"}]
OTHER = {"id": "_200_1", "courseId": "202620-MOCK-CS999", "name": "CS 999 Seminar (mock)", "hasChildren": False}
TAKING = {"id": "_300_1", "courseId": "202620-PD-101", "name": "Professional development (as student)"}
START = datetime(2027, 1, 11, 14, 0, tzinfo=timezone.utc)


def _iso(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _data():
    students = [{"id": f"_5{i:02d}_1", "userName": f"mock{i:02d}", "studentId": f"8000{i:02d}",
                 "name": {"given": f"Student{i:02d}", "family": "Mock"}} for i in range(1, 9)]
    members = [{"userId": "_9_1", "courseId": COURSE["id"], "courseRoleId": "Instructor",
                "availability": {"available": "Yes"},
                "user": {"id": "_9_1", "userName": USER, "name": {"given": "Pat", "family": "Prof"}}}]
    for i, s in enumerate(students):
        members.append({"userId": s["id"], "courseId": COURSE["id"], "courseRoleId": "Student",
                        "childCourseId": CHILDREN[i % 2]["id"], "availability": {"available": "Yes"},
                        "lastAccessed": _iso(START + timedelta(days=30, hours=i)), "user": s})
    cats = [{"id": "_c1_1", "title": "Homework"}, {"id": "_c2_1", "title": "Participation"}]
    cols = []
    for k in range(1, 5):
        cols.append({"id": f"_70{k}_1", "name": f"Homework {k}", "score": {"possible": 20},
                     "gradebookCategoryId": "_c1_1",
                     "grading": {"type": "Attempts", "due": _iso(START + timedelta(days=7 * k, hours=9, minutes=59))}})
    cols.append({"id": "_710_1", "name": "Participation", "score": {"possible": 10},
                 "gradebookCategoryId": "_c2_1", "grading": {"type": "Manual"}})
    cols.append({"id": "_720_1", "name": "Final Grade", "score": {"possible": 90}, "grading": {"type": "Calculated"}})
    cols.append({"id": "_721_1", "name": "Overall Grade", "score": {"possible": 90}, "grading": {"type": "Calculated"}})
    cols.append({"id": "_730_1", "name": "Homework 5", "score": {"possible": 20}, "gradebookCategoryId": "_c1_1",
                 "grading": {"type": "Attempts", "due": _iso(START + timedelta(days=60))}})   # nothing graded yet
    grades, attempts = {c["id"]: [] for c in cols}, {c["id"]: [] for c in cols}
    for i, s in enumerate(students):
        total = 0.0
        for k in range(1, 5):
            cid = f"_70{k}_1"
            if i == 7 and k == 4:          # one missing submission
                continue
            score = 12 + (i * 3 + k * 5) % 9
            due = START + timedelta(days=7 * k, hours=9, minutes=59)
            late = (i + k) % 5 == 0
            sub = due + timedelta(hours=5) if late else due - timedelta(days=1, hours=i)
            if i == 2 and k == 3:          # still needs grading
                grades[cid].append({"userId": s["id"], "columnId": cid, "status": "NeedsGrading"})
                attempts[cid].append({"id": f"_a{i}{k}_1", "userId": s["id"], "status": "NeedsGrading",
                                      "attemptDate": _iso(sub), "created": _iso(sub - timedelta(hours=1))})
                continue
            grades[cid].append({"userId": s["id"], "columnId": cid, "status": "Graded", "score": score,
                                "displayGrade": {"scaleType": "Score", "score": score}})
            if i % 3 == 0:                 # an earlier attempt for some students
                attempts[cid].append({"id": f"_e{i}{k}_1", "userId": s["id"], "status": "Completed", "score": score - 4,
                                      "attemptDate": _iso(sub - timedelta(hours=6))})
            attempts[cid].append({"id": f"_a{i}{k}_1", "userId": s["id"], "status": "Completed", "score": score,
                                  "attemptDate": _iso(sub)})
            total += score
        part = 6 + i % 5
        grades["_710_1"].append({"userId": s["id"], "columnId": "_710_1", "status": "Graded", "score": part,
                                 "displayGrade": {"scaleType": "Score", "score": part}})
        total += part
        pct = round(total / 90 * 100, 2)
        grades["_720_1"].append({"userId": s["id"], "columnId": "_720_1", "status": "Graded", "score": total,
                                 "displayGrade": {"scaleType": "Percent", "score": pct}})
        letter = "A" if pct >= 90 else "B" if pct >= 80 else "C" if pct >= 70 else "D" if pct >= 60 else "F"
        grades["_721_1"].append({"userId": s["id"], "columnId": "_721_1", "status": "Graded", "score": total,
                                 "displayGrade": {"scaleType": "Tabular", "text": letter}})
    return members, cats, cols, grades, attempts


def make_app(sso: bool = False, page_size: int = 3) -> FastAPI:
    app = FastAPI(title="Mock Blackboard Learn")
    sessions: set[str] = set()
    nonces: set[str] = set()
    members, cats, cols, grades, attempts = _data()
    app.state.sessions = sessions

    def page(request: Request, items: list) -> JSONResponse:
        offset = int(request.query_params.get("offset", 0))
        out = {"results": items[offset:offset + page_size]}
        if offset + page_size < len(items):
            q = dict(request.query_params)
            q["offset"] = str(offset + page_size)
            out["paging"] = {"nextPage": request.url.path + "?" + "&".join(f"{k}={v}" for k, v in q.items())}
        return JSONResponse(out)

    def authed(request: Request) -> bool:
        return request.cookies.get("BbRouter") in sessions

    @app.get("/", response_class=HTMLResponse)
    def home(request: Request):
        state = "signed in" if authed(request) else '<a href="/webapps/login/">sign in</a>'
        return f"<!doctype html><title>Mock Blackboard</title><h1>Mock Blackboard</h1><p>You are {state}.</p>"

    @app.get("/ultra/course", response_class=HTMLResponse)
    def ultra(request: Request):
        return f"<!doctype html><title>Mock Ultra</title><h1>Courses</h1><p>{'Signed in' if authed(request) else 'Not signed in'}</p>"

    @app.get("/webapps/login/")
    def login_page():
        if sso:
            return RedirectResponse("https://idp.example.test/saml/login?SAMLRequest=x")
        n = secrets.token_hex(8)
        nonces.add(n)
        return HTMLResponse(f"""<!doctype html><title>Sign in</title>
<form id="login-form" action="/webapps/login/" method="POST">
  <input type="text" name="user_id" id="user_id">
  <input type="password" name="password" id="password">
  <input type="hidden" name="action" value="login">
  <input type="hidden" name="new_loc" value="">
  <input type="hidden" name="blackboard.platform.security.NonceUtil.nonce.ajax" value="{n}">
  <input type="submit" name="login" value="Sign In">
</form>""")

    @app.post("/webapps/login/")
    async def login_post(user_id: str = Form(""), password: str = Form(""),
                         nonce: str = Form("", alias="blackboard.platform.security.NonceUtil.nonce.ajax")):
        if sso or nonce not in nonces or user_id != USER or password != PASSWORD:
            return HTMLResponse("<p id='loginErrorMessage'>The username or password is incorrect.</p>")
        nonces.discard(nonce)
        token = secrets.token_hex(16)
        sessions.add(token)
        r = RedirectResponse("/ultra/course", status_code=302)
        r.set_cookie("BbRouter", token, httponly=True, samesite="lax")
        return r

    @app.get("/mock/sign-in-as-prof")       # for the bridge demo: an "SSO" sign-in in the browser
    def browser_sign_in():
        token = secrets.token_hex(16)
        sessions.add(token)
        r = RedirectResponse("/ultra/course", status_code=302)
        r.set_cookie("BbRouter", token, httponly=True, samesite="lax")
        return r

    def guard(request: Request):
        if not authed(request):
            return JSONResponse({"status": 401, "message": "API request is not authorized."}, status_code=401)
        return None

    @app.get("/learn/api/public/v1/users/me")
    def me(request: Request):
        return guard(request) or {"id": "_9_1", "userName": USER, "name": {"given": "Pat", "family": "Prof"}}

    @app.get("/learn/api/public/v1/users/{user_id}/courses")
    def my_courses(user_id: str, request: Request):
        if (g := guard(request)):
            return g
        rows = [{"userId": "_9_1", "courseId": c["id"], "courseRoleId": role, "course": c}
                for c, role in ((COURSE, "Instructor"), (CHILDREN[0], "Instructor"), (CHILDREN[1], "Instructor"),
                                (OTHER, "Instructor"), (TAKING, "Student"))]
        return page(request, rows)

    def course_by(key: str):
        for c in (COURSE, OTHER, TAKING, *CHILDREN):
            if key in (c["id"], f"courseId:{c['courseId']}"):
                return c
        return None

    @app.get("/learn/api/public/v3/courses/{key}")
    def course(key: str, request: Request):
        if (g := guard(request)):
            return g
        c = course_by(key)
        return c if c else JSONResponse({"status": 404, "message": "Not found"}, status_code=404)

    @app.get("/learn/api/public/v1/courses/{cid}/children")
    def children(cid: str, request: Request):
        if (g := guard(request)):
            return g
        rows = [{"childCourseId": ch["id"], "childCourse": ch} for ch in CHILDREN] if cid == COURSE["id"] else []
        return page(request, rows)

    @app.get("/learn/api/public/v1/courses/{cid}/users")
    def users(cid: str, request: Request):
        if (g := guard(request)):
            return g
        return page(request, members if cid == COURSE["id"] else [])

    @app.get("/learn/api/public/v1/courses/{cid}/gradebook/categories")
    def categories(cid: str, request: Request):
        return guard(request) or page(request, cats)

    @app.get("/learn/api/public/v2/courses/{cid}/gradebook/columns")
    def columns(cid: str, request: Request):
        if (g := guard(request)):
            return g
        return page(request, cols if cid == COURSE["id"] else [])

    @app.get("/learn/api/public/v2/courses/{cid}/gradebook/columns/{col}/users")
    def col_grades(cid: str, col: str, request: Request):
        return guard(request) or page(request, grades.get(col, []))

    @app.get("/learn/api/public/v2/courses/{cid}/gradebook/columns/{col}/attempts")
    def col_attempts(cid: str, col: str, request: Request):
        return guard(request) or page(request, attempts.get(col, []))

    return app


if __name__ == "__main__":
    import argparse

    import uvicorn
    ap = argparse.ArgumentParser()
    ap.add_argument("--sso", action="store_true")
    ap.add_argument("--port", type=int, default=9100)
    a = ap.parse_args()
    uvicorn.run(make_app(sso=a.sso), host="127.0.0.1", port=a.port)
