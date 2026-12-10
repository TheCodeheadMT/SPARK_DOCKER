"""Pull course data straight from Blackboard Learn.

Two ways in, both ending in the same place:

  * Password sign-in (server side). SPARK posts the username and password to the site's own
    Learn login form once, keeps only the resulting Blackboard session cookies (never the
    password), and calls the Learn REST API with them. Works where the site still offers
    Learn's own login (no single sign-on).
  * Browser bridge (bookmarklet). For SSO/MFA sites: the instructor signs in to Blackboard
    as usual, clicks the SPARK bookmarklet in that tab, and SPARK's page asks that tab to
    make the same REST calls. See frontend/src/blackboard/.

Either way the browser collects the raw REST responses into a "bundle" (course, child
courses, memberships, gradebook categories, columns, grades and attempts) and sends it here.
build_exports() turns the bundle into the same Full Gradebook and Grade History files an
instructor would download, plus a manifest with the real due dates and grade categories,
so the existing checks, storage and ingest handle it exactly like an upload.
"""
from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
import pandas as pd

from adapters.bb_ultra.parser import HISTORY_DATE_FMT

LOGIN_PATH = "/webapps/login/"
ME_PATH = "/learn/api/public/v1/users/me"
# Only read-only calls to the public REST API go through SPARK's proxy.
PROXY_PATH_RE = re.compile(r"^/learn/api/public/v\d+/[A-Za-z0-9_\-/:.%]+(\?[A-Za-z0-9_\-.,:=&%]*)?$")
ENCODED_SEPARATORS = re.compile(r"%(2f|2e|5c|00)", re.I)     # no encoded /, ., \ or NUL: they could leave the API
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
GRADEBOOK_FIXED = ["Last Name", "First Name", "Username", "Student ID", "Last Access", "Availability",
                   "Child Course ID"]
HISTORY_HEADER = ["Date", "Column", "Grade Category", "Last Edited by: Name", "Last Edited by: Username",
                  "Last Edited by: Role", "User", "Username", "Submission Attempt Number",
                  "Submission Receipt Number", "Type", "Value", "Attempt Activity", "Event", "Formative Indicator"]
SUBMITTED_ATTEMPT = {"completed", "needsgrading", "needs_grading", "submitted", "graded"}


class BlackboardError(Exception):
    """reason is a short code the UI acts on: sso, bad_credentials, unreachable, not_blackboard,
    not_connected, session_expired, bad_url, bad_path, bad_bundle."""

    def __init__(self, reason: str, message: str, status: int = 400):
        super().__init__(message)
        self.reason, self.message, self.status = reason, message, status


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
def normalize_url(url: str) -> str:
    """The site's origin (https://learn.example.edu) from whatever was pasted (a course link is fine)."""
    raw = (url or "").strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = "https://" + raw
    parts = urlsplit(raw)
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("https", "http") or not host or " " in host:
        raise BlackboardError("bad_url", "Enter your Blackboard address, for example https://learn.example.edu")
    if parts.scheme == "http" and host not in LOCAL_HOSTS:
        raise BlackboardError("bad_url", "Blackboard addresses start with https://")
    port = f":{parts.port}" if parts.port else ""
    return f"{parts.scheme}://{host}{port}"


# ---------------------------------------------------------------------------
# Session store: Blackboard session cookies per SPARK user, never passwords.
# ---------------------------------------------------------------------------
class SessionStore:
    """One small JSON file per SPARK user under DATA_DIR/blackboard_sessions (readable by SPARK only).
    Files survive restarts and are shared by every worker; signing out of Blackboard deletes the file."""

    def __init__(self, root: Path):
        self.root = root

    def _file(self, upn: str) -> Path:
        return self.root / (hashlib.sha256(upn.lower().encode()).hexdigest()[:32] + ".json")

    def load(self, upn: str) -> dict | None:
        try:
            return json.loads(self._file(upn).read_text())
        except (OSError, ValueError):
            return None

    def save(self, upn: str, data: dict) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        f = self._file(upn)
        tmp = f.with_suffix(".part")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as out:
            json.dump(data, out)
        os.replace(tmp, f)

    def delete(self, upn: str) -> None:
        self._file(upn).unlink(missing_ok=True)


def default_http() -> httpx.Client:
    return httpx.Client(timeout=httpx.Timeout(30.0, connect=10.0), follow_redirects=True,
                        headers={"User-Agent": "SPARK (Blackboard gradebook import)"})


def _cookies_out(client: httpx.Client) -> list[list[str]]:
    return [[c.name, c.value or "", c.domain, c.path] for c in client.cookies.jar]


def _cookies_in(client: httpx.Client, cookies: list[list[str]]) -> None:
    for name, value, domain, path in cookies:
        client.cookies.set(name, value, domain=domain, path=path)


# ---------------------------------------------------------------------------
# Password sign-in
# ---------------------------------------------------------------------------
@dataclass
class _Form:
    action: str
    method: str
    fields: dict
    has_password: bool


class _FormParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.forms: list[_Form] = []
        self._cur: _Form | None = None

    def handle_starttag(self, tag, attrs):
        a = {k: (v or "") for k, v in attrs}
        if tag == "form":
            self._cur = _Form(a.get("action", ""), a.get("method", "get").lower(), {}, False)
            self.forms.append(self._cur)
        elif tag == "input" and self._cur is not None:
            name, typ = a.get("name"), a.get("type", "text").lower()
            if typ == "password":
                self._cur.has_password = True
            if name and typ not in ("submit", "button", "image", "reset", "checkbox", "radio"):
                self._cur.fields[name] = a.get("value", "")
            elif name and typ == "submit" and name not in self._cur.fields:
                self._cur.fields[name] = a.get("value", "")

    def handle_endtag(self, tag):
        if tag == "form":
            self._cur = None


def _login_form(html: str) -> _Form | None:
    p = _FormParser()
    p.feed(html)
    forms = [f for f in p.forms if f.has_password]
    # Learn's own form posts user_id + password; prefer it if a page has more than one.
    forms.sort(key=lambda f: "user_id" not in f.fields)
    return forms[0] if forms else None


def _same_site(url: httpx.URL, base: str) -> bool:
    return (url.host or "").lower() == (urlsplit(base).hostname or "").lower()


def login(base: str, username: str, password: str, http=default_http) -> dict:
    """Sign in through Learn's login form. Returns the session to store (cookies, Blackboard user).
    Raises BlackboardError(sso | bad_credentials | unreachable | not_blackboard)."""
    if not base:
        raise BlackboardError("bad_url", "Set your Blackboard address in Settings first.")
    with http() as c:
        try:
            page = c.get(base + LOGIN_PATH)
        except httpx.HTTPError as exc:
            raise BlackboardError("unreachable", f"Couldn't reach {base} ({type(exc).__name__}). Check the "
                                  "address in Settings and that this computer is online.", 502)
        if not _same_site(page.url, base):
            raise BlackboardError("sso", "Your Blackboard site signs in through your school's single sign-on, "
                                  "which SPARK can't do with a password. Use your browser's Blackboard sign-in "
                                  "instead.")
        form = _login_form(page.text) if page.status_code < 400 else None
        if form is None:
            if page.status_code >= 400 and page.status_code != 401:
                raise BlackboardError("not_blackboard", f"{base} didn't answer like a Blackboard Learn site "
                                      f"(HTTP {page.status_code}). Check the address in Settings.", 502)
            raise BlackboardError("sso", "Your Blackboard site has no username and password sign-in (it uses "
                                  "single sign-on). Use your browser's Blackboard sign-in instead.")
        fields = dict(form.fields)
        user_key = "user_id" if "user_id" in fields else next(
            (k for k in fields if re.search(r"user|login|name", k, re.I)), "user_id")
        pw_key = "password" if "password" in fields or not any("pass" in k.lower() for k in fields) else next(
            k for k in fields if "pass" in k.lower())
        fields[user_key] = username
        fields[pw_key] = password
        if "encoded_pw" in fields:          # older Learn releases encode the password in the page's script
            fields["encoded_pw"] = base64.b64encode(password.encode()).decode()
        if "encoded_pw_unicode" in fields:
            fields["encoded_pw_unicode"] = "."
        target = urljoin(str(page.url), form.action or LOGIN_PATH)
        if not _same_site(httpx.URL(target), base):
            raise BlackboardError("sso", "Your Blackboard site's sign-in form sends passwords to another site "
                                  "(single sign-on). Use your browser's Blackboard sign-in instead.")
        try:
            c.post(target, data=fields)
            me = c.get(base + ME_PATH, headers={"Accept": "application/json"})
        except httpx.HTTPError as exc:
            raise BlackboardError("unreachable", f"Blackboard stopped answering during sign-in "
                                  f"({type(exc).__name__}). Try again.", 502)
        if me.status_code != 200:
            raise BlackboardError("bad_credentials", "Blackboard didn't accept that username and password. If you "
                                  "normally sign in through your school's single sign-on page, use your "
                                  "browser's Blackboard sign-in instead.", 401)
        try:
            u = me.json()
        except ValueError:
            raise BlackboardError("not_blackboard", "Signed in, but Blackboard's REST API didn't answer. "
                                  "Use your browser's Blackboard sign-in instead.", 502)
        name = u.get("name") or {}
        return {"base": base, "cookies": _cookies_out(c), "bb_user_id": u.get("id", ""),
                "user_name": u.get("userName", username),
                "display_name": " ".join(x for x in (name.get("given"), name.get("family")) if x) or username,
                "signed_in_at": datetime.now(timezone.utc).isoformat(), "method": "password"}


def proxy_get(session: dict, path: str, http=default_http) -> tuple[int, object]:
    """GET a public REST path with the stored Blackboard session. Returns (status, json body)."""
    if ".." in path or ENCODED_SEPARATORS.search(path) or not PROXY_PATH_RE.match(path):
        raise BlackboardError("bad_path", "Only Blackboard REST API reads are allowed.")
    with http() as c:
        _cookies_in(c, session.get("cookies", []))
        try:
            r = c.get(session["base"] + path, headers={"Accept": "application/json"}, follow_redirects=False)
        except httpx.HTTPError as exc:
            raise BlackboardError("unreachable", f"Couldn't reach Blackboard ({type(exc).__name__}).", 502)
    if r.status_code in (401, 302, 303):
        raise BlackboardError("session_expired", "Your Blackboard sign-in has expired. Sign in again.", 401)
    try:
        body = r.json()
    except ValueError:
        body = {"message": r.text[:300]}
    return r.status_code, body


# ---------------------------------------------------------------------------
# Bundle -> export files
# ---------------------------------------------------------------------------
@dataclass
class Exports:
    gradebook_csv: str
    history_csv: str
    manifest: pd.DataFrame
    course_code: str
    course_name: str
    bb_course_pk: str
    students: int
    items: int


def safe_code(course_id: str) -> str:
    """Learn's courseId as a SPARK course folder name (letters, digits, '.', '_', '-')."""
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", (course_id or "").strip()).strip("-.")
    return s[:100]


def _tz(name: str | None):
    try:
        return ZoneInfo(name) if name else timezone.utc
    except (ZoneInfoNotFoundError, ValueError):
        return timezone.utc


def _local(ts, tz) -> datetime | None:
    """Learn's UTC timestamps as naive local time, the way the exports write them."""
    if not ts:
        return None
    try:
        t = pd.Timestamp(ts)
    except (ValueError, TypeError):
        return None
    if pd.isna(t):
        return None
    if t.tzinfo is None:
        t = t.tz_localize("UTC")
    return t.tz_convert(tz).tz_localize(None).to_pydatetime()


def _fmt_num(x) -> str:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return ""
    return f"{round(v, 5):g}" if abs(v) < 1e6 else f"{v:.2f}"


def _num_id(bb_id: str, fallback: int) -> str:
    m = re.search(r"\d+", str(bb_id or ""))
    return m.group(0) if m else str(900000 + fallback)


def _list(bundle: dict, key: str) -> list:
    v = bundle.get(key) or []
    if not isinstance(v, list):
        raise BlackboardError("bad_bundle", f"Blackboard data is incomplete ({key}).")
    return [x for x in v if isinstance(x, dict)]


def _scale(grades: list[dict]) -> str:
    """Most common display scale of a calculated column's grades: Percent, Score, Tabular (letters) ..."""
    seen = [((g.get("displayGrade") or {}).get("scaleType") or "") for g in grades]
    seen = [s for s in seen if s]
    return max(set(seen), key=seen.count) if seen else "Percent"


def build_exports(bundle: dict, tz_name: str | None = None) -> Exports:
    if not isinstance(bundle, dict) or not isinstance(bundle.get("course"), dict):
        raise BlackboardError("bad_bundle", "Blackboard data is incomplete (course).")
    tz = _tz(tz_name)
    course = bundle["course"]
    code = safe_code(course.get("courseId") or course.get("externalId") or "")
    if len(code) < 2:
        raise BlackboardError("bad_bundle", "Blackboard didn't return a course ID for this course.")
    grades_by_col = bundle.get("grades") or {}
    attempts_by_col = bundle.get("attempts") or {}
    if not isinstance(grades_by_col, dict) or not isinstance(attempts_by_col, dict):
        raise BlackboardError("bad_bundle", "Blackboard data is incomplete (grades).")

    # child course pk -> its courseId (the section's "Child Course ID")
    child_code = {}
    for ch in _list(bundle, "children"):
        cc = ch.get("childCourse") or {}
        pk = ch.get("childCourseId") or cc.get("id") or ch.get("id")
        if pk:
            child_code[pk] = cc.get("courseId") or ch.get("courseId") or pk

    students: dict[str, dict] = {}            # userId -> row
    for m in _list(bundle, "memberships"):
        if (m.get("courseRoleId") or "") != "Student":
            continue
        u = m.get("user") or {}
        uname = (u.get("userName") or "").strip()
        if not uname or m.get("userId") in students:
            continue
        name = u.get("name") or {}
        avail = ((m.get("availability") or {}).get("available") or "Yes")
        last = _local(m.get("lastAccessed"), tz)
        students[m.get("userId")] = {
            "Last Name": name.get("family") or "", "First Name": name.get("given") or "", "Username": uname,
            "Student ID": u.get("studentId") or "", "Last Access": last.strftime("%Y-%m-%d %H:%M:%S") if last else "",
            "Availability": "Yes" if str(avail).lower() == "yes" else "No",
            "Child Course ID": child_code.get(m.get("childCourseId"), m.get("childCourseId") or ""),
        }
    if not students:
        raise BlackboardError("bad_bundle", "Blackboard returned no students for this course. Check that you "
                              "teach it and that students are enrolled.")

    categories = {c.get("id"): (c.get("title") or c.get("name") or "") for c in _list(bundle, "categories")}
    columns = _list(bundle, "columns")
    headers: list[str] = []
    cells: dict[str, dict[str, str]] = {}      # header -> userId -> value
    manifest_rows = []
    history = []
    used_ids: set[str] = set()
    for i, col in enumerate(columns):
        cid = col.get("id")
        name = (col.get("name") or col.get("displayName") or "").strip()
        if not cid or not name:
            continue
        grading = col.get("grading") or {}
        possible = (col.get("score") or {}).get("possible") or 0
        grades = [g for g in (grades_by_col.get(cid) or []) if isinstance(g, dict)]
        num = _num_id(cid, i)
        while num in used_ids:
            num = str(int(num) + 1000000)
        used_ids.add(num)
        calculated = (grading.get("type") or "") == "Calculated"
        if calculated:
            scale = _scale(grades)
            disp = "Letter" if scale == "Tabular" else "Percentage"
            header = f"{name} [Total Pts: up to {_fmt_num(possible) or 0} {disp}] |{num}"
        else:
            header = f"{name} [Total Pts: {_fmt_num(possible) or 0} Score] |{num}"
        headers.append(header)
        vals: dict[str, str] = {}
        for g in grades:
            uid = g.get("userId")
            if uid not in students:
                continue
            dg = g.get("displayGrade") or {}
            if g.get("exempt"):
                vals[uid] = "Exempt"
            elif calculated:
                if disp == "Letter":
                    vals[uid] = (dg.get("text") or g.get("text") or "").strip()
                elif dg.get("scaleType") == "Percent" and dg.get("score") is not None:
                    vals[uid] = _fmt_num(dg.get("score"))
                elif g.get("score") is not None and possible:
                    vals[uid] = _fmt_num(float(g["score"]) / float(possible) * 100)
            elif g.get("score") is not None and (g.get("status") or "") != "NeedsGrading":
                vals[uid] = _fmt_num(g["score"])
            elif (g.get("status") or "") == "NeedsGrading":
                vals[uid] = "Needs Grading"
            elif g.get("score") is not None:
                vals[uid] = _fmt_num(g["score"])
        cells[header] = vals
        if calculated:
            continue
        category = categories.get(col.get("gradebookCategoryId"), "")
        due = _local(grading.get("due"), tz)
        manifest_rows.append({"ASSIGNMENT_NAME": name, "DUE_AT": due.isoformat(sep=" ") if due else "",
                              "GRADE_CATEGORY": category})
        per_user: dict[str, list] = {}
        for a in attempts_by_col.get(cid) or []:
            if not isinstance(a, dict) or a.get("userId") not in students:
                continue
            when = _local(a.get("attemptDate") or a.get("created"), tz)
            status = str(a.get("status") or "").replace(" ", "").lower()
            if when is None or (status and status not in SUBMITTED_ATTEMPT):
                continue
            per_user.setdefault(a["userId"], []).append((when, a))
        for uid, items in per_user.items():
            st = students[uid]
            for n, (when, a) in enumerate(sorted(items, key=lambda x: x[0]), start=1):
                stamp = when.strftime(HISTORY_DATE_FMT)
                history.append({
                    "Date": stamp, "Column": name, "Grade Category": category,
                    "Last Edited by: Name": f"{st['First Name']} {st['Last Name']}".strip(),
                    "Last Edited by: Username": st["Username"], "Last Edited by: Role": "S",
                    "User": f"{st['First Name']} {st['Last Name']}".strip(), "Username": st["Username"],
                    "Submission Attempt Number": str(n), "Submission Receipt Number": str(a.get("id") or ""),
                    "Type": "Grade", "Value": _fmt_num(a.get("score")), "Attempt Activity": stamp,
                    "Event": "Attempt submitted", "Formative Indicator": "",
                })
    if not any(not h.split("[Total Pts:", 1)[1].lstrip().startswith("up to") for h in headers):
        raise BlackboardError("bad_bundle", "This course's gradebook has no graded items yet.")

    gb = io.StringIO()
    w = csv.writer(gb, lineterminator="\n")
    w.writerow(GRADEBOOK_FIXED + headers)
    for uid, st in students.items():
        w.writerow([st[k] for k in GRADEBOOK_FIXED] + [cells[h].get(uid, "") for h in headers])
    gh = io.StringIO()
    w = csv.DictWriter(gh, fieldnames=HISTORY_HEADER, lineterminator="\n")
    w.writeheader()
    w.writerows(sorted(history, key=lambda r: datetime.strptime(r["Date"], HISTORY_DATE_FMT), reverse=True))
    manifest = pd.DataFrame(manifest_rows, columns=["ASSIGNMENT_NAME", "DUE_AT", "GRADE_CATEGORY"])
    manifest = manifest.drop_duplicates("ASSIGNMENT_NAME")
    return Exports(gradebook_csv=gb.getvalue(), history_csv=gh.getvalue(), manifest=manifest, course_code=code,
                   course_name=(course.get("name") or code).strip()[:300], bb_course_pk=str(course.get("id") or ""),
                   students=len(students), items=len(manifest_rows))
