import { useQueryClient } from '@tanstack/react-query'
import { useCallback, useEffect, useRef, useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { api, ApiError, type BbImportResult, type BbSettings } from '../api'
import { bridgeGet, watchBridge } from '../blackboard/bridge'
import { currentConnection, needsSignIn, proxyGet, type BbConnection } from '../blackboard/connection'
import { browserTimeZone, listTeachingCourses, pullCourse, type BbCourse, type Progress } from '../blackboard/pull'
import BookmarkletLink from './BookmarkletLink'

type Target = { mode: 'add' } | { mode: 'update'; courseId: string; courseName: string }
type Phase = 'loading' | 'address' | 'signin' | 'bridge' | 'pick' | 'pulling' | 'result'

const errMsg = (e: unknown) => (e instanceof Error ? e.message : String(e))
const sparkCode = (courseId: string) => 'bb:' + courseId.trim().replace(/[^A-Za-z0-9._-]+/g, '-').replace(/^[-.]+|[-.]+$/g, '')

/** Sign in to Blackboard (password, or the browser bridge if that fails), then add or update a course from it. */
export default function BlackboardDialog({ target: initialTarget, onClose, existing = [] }:
  { target: Target; onClose: () => void; existing?: string[] }) {
  const [target] = useState(initialTarget)      // fixed for the dialog's life (callers pass a new object each render)
  const qc = useQueryClient()
  const navigate = useNavigate()
  const [phase, setPhase] = useState<Phase>('loading')
  const [settings, setSettings] = useState<BbSettings | null>(null)
  const [conn, setConn] = useState<BbConnection | null>(null)
  const [note, setNote] = useState<string | null>(null)       // why we're asking (e.g. single sign-on)
  const [err, setErr] = useState<string | null>(null)
  const [courses, setCourses] = useState<BbCourse[] | null>(null)
  const [filter, setFilter] = useState('')
  const [progress, setProgress] = useState<Progress | null>(null)
  const [result, setResult] = useState<BbImportResult | null>(null)
  const box = useRef<HTMLDivElement>(null)
  const connRef = useRef<BbConnection | null>(null)
  const pulling = phase === 'pulling'

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape' && !pulling) onClose() }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose, pulling])
  useEffect(() => { box.current?.focus() }, [phase])

  const fail = useCallback((e: unknown) => {
    if (needsSignIn(e)) {
      setNote(connRef.current?.via === 'bridge'
        ? 'The connection to your Blackboard tab was lost. Click the bookmark in Blackboard again.'
        : 'Your Blackboard sign-in has expired. Sign in again.')
      setPhase(connRef.current?.via === 'bridge' ? 'bridge' : 'signin')
      return
    }
    if (e instanceof ApiError && e.reason === 'wrong_course') { setErr(e.message); setPhase('result'); return }
    setErr(errMsg(e))
    setPhase((p) => (p === 'pulling' ? 'result' : p))
  }, [])

  const run = useCallback(async (c: BbConnection, course?: BbCourse) => {
    setConn(c); connRef.current = c; setErr(null)
    if (target.mode === 'add' && !course) {
      setPhase('pick')
      try { setCourses(await listTeachingCourses(c.get)) } catch (e) { fail(e) }
      return
    }
    setPhase('pulling')
    setProgress({ done: 0, total: 1, step: 'Connecting' })
    try {
      const key = target.mode === 'update'
        ? await api.bbLink(target.courseId).then((l) => ({ pk: l.bb_course_pk, code: l.course_code }))
        : { pk: course!.id, code: course!.courseId }
      const bundle = await pullCourse(c.get, key, setProgress)
      setProgress({ done: 1, total: 1, step: 'Checking and importing' })
      const body = { bundle, tz: browserTimeZone(), via: c.via }
      const r = target.mode === 'update' ? await api.bbUpdate(target.courseId, body) : await api.bbAdd(body)
      setResult(r)
      setPhase('result')
      qc.invalidateQueries({ queryKey: ['courses'] })
      if (target.mode === 'update') qc.invalidateQueries()
    } catch (e) { fail(e) }
  }, [target, qc, fail])

  // Start: settings, then any connection that already works.
  useEffect(() => {
    let live = true
    ;(async () => {
      try {
        const s = await api.bbSettings()
        if (!live) return
        setSettings(s)
        if (!s.url) { setPhase('address'); return }
        const c = await currentConnection(s.connected)
        if (!live) return
        if (c) run(c)
        else setPhase('signin')
      } catch (e) { if (live) { setErr(errMsg(e)); setPhase('signin') } }
    })()
    return () => { live = false }
  }, [run])

  // While waiting on the bridge, carry on as soon as the Blackboard tab connects.
  useEffect(() => {
    if (phase !== 'bridge') return
    return watchBridge((up) => { if (up) run({ via: 'bridge', get: bridgeGet }) })
  }, [phase, run])

  const title = target.mode === 'add' ? 'Add a course from Blackboard' : `Update ${target.courseName} from Blackboard`

  return (
    <div className="modal-backdrop" onMouseDown={(e) => { if (e.target === e.currentTarget && !pulling) onClose() }}>
      <div className="modal bb-modal" role="dialog" aria-modal="true" aria-labelledby="bb-title" tabIndex={-1} ref={box}>
        <h2 id="bb-title">{title}</h2>
        {phase === 'loading' && <p className="muted">Connecting to Blackboard…</p>}

        {phase === 'address' && (
          <AddressForm onSaved={(s) => { setSettings(s); setPhase('signin') }} />
        )}

        {phase === 'signin' && settings && (
          <SignInForm settings={settings} note={note}
                      onSignedIn={(s) => { setSettings(s); setNote(null); run({ via: 'password', get: proxyGet }) }}
                      onUseBrowser={(why) => { setNote(why); setPhase('bridge') }} />
        )}

        {phase === 'bridge' && settings && (
          <div className="bb-bridge-steps">
            {note && <p className="notice small">{note}</p>}
            <p className="small">Use the Blackboard sign-in you already have in this browser. Your password stays with Blackboard.</p>
            <ol className="small howto">
              <li>Drag this bookmark to your bookmarks bar (only needed once): <BookmarkletLink bbUrl={settings.url} /></li>
              <li><a href={settings.url} target="_blank" rel="noreferrer">Open Blackboard</a> in a new tab and sign in as usual.</li>
              <li>In that Blackboard tab, click the <strong>SPARK ⇄ Blackboard</strong> bookmark. A small SPARK window opens; keep it
                open until this finishes.</li>
            </ol>
            <p className="small muted waiting" role="status"><span className="spinner" aria-hidden="true" /> Waiting for your Blackboard tab…</p>
            <button type="button" className="linkish small" onClick={() => { setNote(null); setPhase('signin') }}>Sign in with a username and password instead</button>
          </div>
        )}

        {phase === 'pick' && (
          <div className="bb-pick">
            <p className="small muted">Connected {conn?.via === 'bridge' ? 'through your Blackboard tab' : `as ${settings?.user?.name ?? 'you'}`}.
              Courses you teach in Blackboard:</p>
            {!courses && !err && <p className="muted small">Loading your courses…</p>}
            {courses && courses.length > 6 && (
              <input className="bb-filter" placeholder="Filter by name or course ID" value={filter} onChange={(e) => setFilter(e.target.value)}
                     aria-label="Filter courses" />
            )}
            {courses && courses.length === 0 && <p className="small">Blackboard lists no courses where you are an instructor.</p>}
            {courses && (
              <ul className="bb-course-list">
                {courses.filter((c) => !filter || `${c.name} ${c.courseId}`.toLowerCase().includes(filter.toLowerCase())).map((c) => {
                  const have = existing.some((id) => id.toLowerCase() === sparkCode(c.courseId).toLowerCase())
                  return (
                    <li key={c.id}>
                      <span><strong>{c.name}</strong> <span className="small muted">{c.courseId}{c.role !== 'Instructor' ? ` · ${c.role}` : ''}</span></span>
                      {have ? <span className="pill">In SPARK</span>
                        : <button className="btn small-btn" onClick={() => run(conn!, c)}>Add</button>}
                    </li>
                  )
                })}
              </ul>
            )}
          </div>
        )}

        {phase === 'pulling' && progress && (
          <div className="bb-progress" role="status">
            <p className="small">{progress.step}{progress.total > 1 ? ` (${progress.done} of ${progress.total})` : ''}…</p>
            <progress max={Math.max(progress.total, 1)} value={progress.done} />
            <p className="small muted">Reading from Blackboard {conn?.via === 'bridge' ? 'through your Blackboard tab' : ''}. Large courses take a minute.</p>
          </div>
        )}

        {phase === 'result' && (
          <ResultView result={result} error={err} mode={target.mode} onOpen={(id) => { onClose(); navigate(`/courses/${encodeURIComponent(id)}`) }} />
        )}

        {err && phase !== 'result' && <p className="error small">{err}</p>}
        <div className="modal-actions">
          {phase === 'result' && target.mode === 'add' && !result?.ok && conn && (
            <button className="btn ghost" onClick={() => { setErr(null); setResult(null); run(conn) }}>Choose another course</button>
          )}
          <button className="btn ghost" onClick={onClose} disabled={pulling}>
            {phase === 'result' ? 'Close' : 'Cancel'}</button>
        </div>
        {target.mode === 'add' && phase !== 'result' && phase !== 'pulling' && (
          <p className="small muted">Prefer files? Close this and use <strong>Add from exports</strong> to upload the gradebook downloads instead.</p>
        )}
      </div>
    </div>
  )
}

function AddressForm({ onSaved }: { onSaved: (s: BbSettings) => void }) {
  const [url, setUrl] = useState('')
  const [err, setErr] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  return (
    <form onSubmit={async (e) => {
      e.preventDefault(); setBusy(true); setErr(null)
      try { onSaved(await api.saveBbSettings(url)) } catch (x) { setErr(errMsg(x)) } finally { setBusy(false) }
    }}>
      <label className="field">
        <strong>Your Blackboard address</strong>
        <input value={url} onChange={(e) => setUrl(e.target.value)} placeholder="https://learn.yourschool.edu" autoFocus required
               inputMode="url" autoComplete="url" />
        <span className="small muted">Copy it from your browser's address bar while you're in Blackboard. You can change it later in Settings.</span>
      </label>
      {err && <p className="error small">{err}</p>}
      <button className="btn" disabled={busy || !url.trim()}>{busy ? 'Saving…' : 'Save and continue'}</button>
    </form>
  )
}

function SignInForm({ settings, note, onSignedIn, onUseBrowser }:
  { settings: BbSettings; note: string | null; onSignedIn: (s: BbSettings) => void; onUseBrowser: (why: string | null) => void }) {
  const [user, setUser] = useState(settings.user?.user_name ?? '')
  const [pw, setPw] = useState('')
  const [err, setErr] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  return (
    <form onSubmit={async (e) => {
      e.preventDefault(); setBusy(true); setErr(null)
      try {
        const s = await api.bbLogin(user, pw)
        setPw('')
        onSignedIn(s)
      } catch (x) {
        setPw('')
        if (x instanceof ApiError && x.reason === 'sso') { onUseBrowser(x.message); return }
        setErr(errMsg(x))
      } finally { setBusy(false) }
    }}>
      {note && <p className="notice small">{note}</p>}
      <p className="small">Sign in to <strong>{settings.url.replace(/^https?:\/\//, '')}</strong> with your Blackboard username and password.
        SPARK uses them once to sign in and doesn't keep the password.</p>
      <div className="two-col tight-cols">
        <label className="field"><strong>Username</strong>
          <input value={user} onChange={(e) => setUser(e.target.value)} autoComplete="username" autoFocus required /></label>
        <label className="field"><strong>Password</strong>
          <input type="password" value={pw} onChange={(e) => setPw(e.target.value)} autoComplete="current-password" required /></label>
      </div>
      {err && <p className="error small">{err}</p>}
      <div className="card-actions">
        <button className="btn" disabled={busy || !user.trim() || !pw}>{busy ? 'Signing in…' : 'Sign in'}</button>
        <button type="button" className="btn ghost" onClick={() => onUseBrowser(null)}>Use my browser's Blackboard sign-in</button>
      </div>
      <p className="small muted">If your school signs in to Blackboard through a single sign-on page (Microsoft, Okta, and so on), use your browser's sign-in.</p>
      <p className="small muted">Blackboard address wrong? Change it in <Link to="/settings">Settings</Link>.</p>
    </form>
  )
}

function ResultView({ result, error, mode, onOpen }:
  { result: BbImportResult | null; error: string | null; mode: 'add' | 'update'; onOpen: (id: string) => void }) {
  if (!result) return <p className="error">{error ?? 'Something went wrong.'}</p>
  const b = result.blackboard
  const failed = result.run?.status === 'failed'
  return (
    <div className="bb-result">
      {result.ok ? (
        <p className={failed ? 'error' : 'ok-text'}>
          {failed ? `Saved, but the ingest failed: ${result.run?.error}`
            : result.note ?? (result.run?.status === 'skipped' ? 'Nothing had changed since the last update.'
              : mode === 'add' ? 'Course added.' : 'Course updated.')}
        </p>
      ) : <p className="error">The Blackboard data couldn't be imported.</p>}
      {b && <p className="small muted">{b.course_name} ({b.course_code}): {b.students} students, {b.items} graded items, real due dates and categories from Blackboard.</p>}
      {result.errors.length > 0 && <ul className="msgs error-list">{result.errors.map((m) => <li key={m}>{m}</li>)}</ul>}
      {result.warnings.length > 0 && <ul className="msgs warn-list">{result.warnings.map((m) => <li key={m}>{m}</li>)}</ul>}
      {error && <p className="error small">{error}</p>}
      {result.ok && result.course_id && mode === 'add' && !failed && (
        <button className="btn" onClick={() => onOpen(result.course_id!)}>Open the course</button>
      )}
    </div>
  )
}
