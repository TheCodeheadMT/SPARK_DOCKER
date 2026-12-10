"""Add and update courses straight from Blackboard Learn (see services/blackboard.py).

  GET/PUT /api/blackboard/settings        the user's Blackboard address and sign-in state
  POST    /api/blackboard/login           password sign-in; stores the Blackboard session, never the password
  POST    /api/blackboard/logout
  GET     /api/blackboard/proxy?path=     read-only Learn REST call with the stored session
  POST    /api/blackboard/courses         add a course from a bundle of Learn REST data
  GET     /api/courses/{id}/blackboard    which Learn course a SPARK course comes from
  POST    /api/courses/{id}/blackboard    update a course from a bundle

The browser collects the bundle, through the proxy (password sign-in) or through the
bookmarklet bridge in the instructor's own Blackboard tab (single sign-on).
"""
from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from spark_api.auth.base import User
from spark_api.db import AuditEvent, BlackboardLink, Database, UserPreference
from spark_api.deps import CourseContext, current_user, get_db, require_course_role
from spark_api.routers.uploads import add_course_from_files, bb_adapter, check_course_files, workdir
from spark_api.services import blackboard as B
from spark_api.services import uploads as U

router = APIRouter(prefix="/api")


def _store(request: Request) -> B.SessionStore:
    st = request.app.state
    if getattr(st, "bb_sessions", None) is None:
        st.bb_sessions = B.SessionStore(st.settings.data_dir / "blackboard_sessions")
    return st.bb_sessions


def _http(request: Request):
    return getattr(request.app.state, "bb_http", None) or B.default_http


def _bb_url(request: Request, db: Database, user: User) -> str:
    with db.session() as s:
        p = s.get(UserPreference, user.upn)
        prefs = (p.prefs or {}) if p else {}
    if "bb_url" in prefs:
        return prefs["bb_url"] or ""
    try:
        return B.normalize_url(request.app.state.settings.bb_url)
    except B.BlackboardError:
        return ""


def _session(request: Request, db: Database, user: User) -> dict | None:
    sess = _store(request).load(user.upn)
    if sess and sess.get("base") != _bb_url(request, db, user):
        return None                     # signed in to a different site than the one now in Settings
    return sess


def _err(e: B.BlackboardError) -> JSONResponse:
    return JSONResponse({"detail": e.message, "reason": e.reason}, status_code=e.status)


def _audit(db: Database, upn: str, action: str, course_id: str = "", target: str = "") -> None:
    with db.session() as s:
        s.add(AuditEvent(upn=upn, action=action, course_id=course_id, target=target[:200]))
        s.commit()


# ---------------------------------------------------------------- settings and sign-in
@router.get("/blackboard/settings")
def get_settings(request: Request, user: User = Depends(current_user), db: Database = Depends(get_db)):
    url = _bb_url(request, db, user)
    sess = _session(request, db, user)
    return {"url": url, "default_url": request.app.state.settings.bb_url, "connected": bool(sess),
            "user": ({"name": sess.get("display_name"), "user_name": sess.get("user_name"),
                      "signed_in_at": sess.get("signed_in_at")} if sess else None),
            "uploads_enabled": request.app.state.settings.uploads_enabled}


class BbSettings(BaseModel):
    url: str = Field("", max_length=500)


@router.put("/blackboard/settings")
def put_settings(body: BbSettings, request: Request, user: User = Depends(current_user),
                 db: Database = Depends(get_db)):
    try:
        url = B.normalize_url(body.url)
    except B.BlackboardError as e:
        return _err(e)
    with db.session() as s:
        p = s.get(UserPreference, user.upn) or UserPreference(upn=user.upn, prefs={})
        p.prefs = {**(p.prefs or {}), "bb_url": url}
        s.merge(p)
        s.commit()
    sess = _store(request).load(user.upn)
    if sess and sess.get("base") != url:
        _store(request).delete(user.upn)
    return get_settings(request, user, db)


class Login(BaseModel):
    username: str = Field(..., min_length=1, max_length=200)
    password: str = Field(..., min_length=1, max_length=500)


@router.post("/blackboard/login")
async def bb_login(body: Login, request: Request, user: User = Depends(current_user), db: Database = Depends(get_db)):
    base = _bb_url(request, db, user)
    try:
        sess = await run_in_threadpool(B.login, base, body.username.strip(), body.password, _http(request))
    except B.BlackboardError as e:
        return _err(e)
    _store(request).save(user.upn, sess)
    _audit(db, user.upn, "blackboard_sign_in", target=base)
    return get_settings(request, user, db)


@router.post("/blackboard/logout")
def bb_logout(request: Request, user: User = Depends(current_user), db: Database = Depends(get_db)):
    _store(request).delete(user.upn)
    return get_settings(request, user, db)


@router.get("/blackboard/proxy")
async def bb_proxy(path: str, request: Request, user: User = Depends(current_user), db: Database = Depends(get_db)):
    sess = _session(request, db, user)
    if not sess:
        return _err(B.BlackboardError("not_connected", "Sign in to Blackboard first.", 401))
    try:
        status, body = await run_in_threadpool(B.proxy_get, sess, path, _http(request))
    except B.BlackboardError as e:
        if e.reason == "session_expired":
            _store(request).delete(user.upn)
        return _err(e)
    return JSONResponse({"status": status, "body": body})


# ---------------------------------------------------------------- import
async def _bundle_body(request: Request) -> dict:
    limit = request.app.state.settings.upload_max_mb * 1024 * 1024
    raw = b""
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > limit:
            raise HTTPException(status_code=413, detail="The Blackboard data is too large.")
    try:
        body = json.loads(raw)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid request.")
    if not isinstance(body, dict) or not isinstance(body.get("bundle"), dict):
        raise HTTPException(status_code=400, detail="Invalid request: no Blackboard data.")
    return body


def _write(tmpdir, ex: B.Exports) -> list[U.InspectedFile]:
    gb, gh = tmpdir / "gradebook.csv", tmpdir / "grade_history.csv"
    gb.write_text(ex.gradebook_csv, encoding="utf-8")
    gh.write_text(ex.history_csv, encoding="utf-8")
    return [U.inspect("blackboard-full-gradebook.csv", gb), U.inspect("blackboard-grade-history.csv", gh)]


def _link(s, course_id: str, base: str, ex: B.Exports, upn: str) -> None:
    link = s.get(BlackboardLink, course_id) or BlackboardLink(course_id=course_id)
    link.bb_url, link.bb_course_pk, link.bb_course_code, link.linked_by = base, ex.bb_course_pk, ex.course_code, upn
    s.merge(link)


def _summary(ex: B.Exports, via: str) -> dict:
    return {"blackboard": {"course_code": ex.course_code, "course_name": ex.course_name, "students": ex.students,
                           "items": ex.items, "via": via}}


@router.post("/blackboard/courses")
async def add_from_blackboard(request: Request, user: User = Depends(current_user), db: Database = Depends(get_db)):
    """Add a course from Learn REST data. Body: {bundle, tz, name?, via}."""
    ad = bb_adapter(request)
    if not set(user.roles) & {"Instructor", "CourseDirector", "Admin"}:
        raise HTTPException(status_code=403, detail="Only instructors can add courses.")
    body = await _bundle_body(request)
    base = _bb_url(request, db, user)
    via = str(body.get("via") or "")[:20]
    try:
        ex = await run_in_threadpool(B.build_exports, body["bundle"], body.get("tz"))
    except B.BlackboardError as e:
        return _err(e)
    name = str(body.get("name") or "").strip() or ex.course_name
    with workdir(request) as tmpdir:
        inspected = await run_in_threadpool(_write, tmpdir, ex)
        out = await add_course_from_files(
            request, inspected, ex.course_code, name, False, user, db, ad, manifest=ex.manifest,
            on_created=lambda s, cid: _link(s, cid, base, ex, user.upn))
    if out.get("course_id"):
        _audit(db, user.upn, "blackboard_pull", out["course_id"], f"add {ex.bb_course_pk} via {via}")
    return {**out, **_summary(ex, via)}


@router.get("/courses/{course_id}/blackboard")
def course_link(course_id: str, request: Request, ctx: CourseContext = Depends(require_course_role("Instructor")),
                db: Database = Depends(get_db)):
    with db.session() as s:
        link = s.get(BlackboardLink, course_id)
    code = ctx.course.source or course_id.split(":", 1)[-1]
    return {"course_id": course_id, "course_code": code,
            "bb_course_pk": link.bb_course_pk if link else None,
            "bb_url": link.bb_url if link else None,
            "bb_course_code": link.bb_course_code if link else None}


@router.post("/courses/{course_id}/blackboard")
async def update_from_blackboard(course_id: str, request: Request,
                                 ctx: CourseContext = Depends(require_course_role("Instructor")),
                                 db: Database = Depends(get_db)):
    """Update a course from Learn REST data. Body: {bundle, tz, via}."""
    ad = bb_adapter(request)
    if ctx.course.lms != "bb":
        raise HTTPException(status_code=400, detail="Only Blackboard courses can be updated from Blackboard.")
    body = await _bundle_body(request)
    base = _bb_url(request, db, ctx.user)
    via = str(body.get("via") or "")[:20]
    try:
        ex = await run_in_threadpool(B.build_exports, body["bundle"], body.get("tz"))
    except B.BlackboardError as e:
        return _err(e)
    with db.session() as s:
        link = s.get(BlackboardLink, course_id)
    expected = (link.bb_course_pk if link else "") or ""
    code = (ctx.course.source or "").lower()
    if (expected and expected != ex.bb_course_pk) or (not expected and ex.course_code.lower() != code):
        return JSONResponse({"detail": f"That Blackboard course ({ex.course_code}) isn't the one this SPARK course "
                             f"comes from ({ctx.course.source}).", "reason": "wrong_course"}, status_code=409)
    with workdir(request) as tmpdir:
        inspected = await run_in_threadpool(_write, tmpdir, ex)
        out = await check_course_files(request, ctx, db, ad, inspected, False, manifest=ex.manifest)
    if out.get("ok"):
        with db.session() as s:
            _link(s, course_id, base, ex, ctx.user.upn)
            s.commit()
        _audit(db, ctx.user.upn, "blackboard_pull", course_id, f"update {ex.bb_course_pk} via {via}")
    return {**out, **_summary(ex, via)}
