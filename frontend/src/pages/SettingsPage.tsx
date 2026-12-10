import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useState } from 'react'
import { api, type BbSettings } from '../api'
import { watchBridge } from '../blackboard/bridge'
import BlackboardDialog from '../components/BlackboardDialog'
import BookmarkletLink from '../components/BookmarkletLink'
import { timeAgo } from '../components/IngestStatus'

export default function SettingsPage() {
  const qc = useQueryClient()
  const q = useQuery({ queryKey: ['bb-settings'], queryFn: api.bbSettings })
  const courses = useQuery({ queryKey: ['courses'], queryFn: api.courses })
  const [url, setUrl] = useState<string | null>(null)
  const [adding, setAdding] = useState(false)
  const [bridge, setBridge] = useState(false)
  const set = (s: BbSettings) => qc.setQueryData(['bb-settings'], s)
  const save = useMutation({ mutationFn: (u: string) => api.saveBbSettings(u), onSuccess: (s) => { set(s); setUrl(null) } })
  const logout = useMutation({ mutationFn: api.bbLogout, onSuccess: set })
  useEffect(() => watchBridge(setBridge), [])

  if (q.isLoading) return <p className="muted">Loading settings…</p>
  if (q.error) return <p className="error">{(q.error as Error).message}</p>
  const s = q.data!
  const value = url ?? s.url
  const dirty = url !== null && url.trim() !== s.url

  return (
    <section className="settings">
      <div className="page-head"><h1>Settings</h1></div>

      <div className="card">
        <h2>Blackboard</h2>
        <p className="small muted">Connect SPARK to your Blackboard Learn site to add courses and update their gradebooks with one
          click, instead of downloading and uploading exports. Uploading exports keeps working either way.</p>
        <form className="bb-url-form" onSubmit={(e) => { e.preventDefault(); save.mutate(value) }}>
          <label className="field">
            <strong>Blackboard address</strong>
            <input value={value} onChange={(e) => setUrl(e.target.value)} placeholder="https://learn.yourschool.edu"
                   inputMode="url" autoComplete="url" />
            <span className="small muted">The address of your school's Blackboard site. Pasting any Blackboard link works; SPARK keeps
              just the site address.{s.default_url && !s.url ? ` Your administrator suggests ${s.default_url}.` : ''}</span>
          </label>
          <div className="card-actions">
            <button className="btn" disabled={!dirty || save.isPending}>{save.isPending ? 'Saving…' : 'Save'}</button>
            {dirty && <button type="button" className="btn ghost" onClick={() => setUrl(null)}>Undo</button>}
          </div>
          {save.isError && <p className="error small">{(save.error as Error).message}</p>}
          {save.isSuccess && !dirty && <p className="ok-text small">Saved.</p>}
        </form>
      </div>

      {s.url && (
        <div className="card">
          <h2>Signing in to Blackboard</h2>
          <h3>1. Username and password</h3>
          <p className="small muted">For Blackboard sites with their own sign-in page. SPARK signs in once and keeps only the Blackboard
            session (until it expires or you sign out), never your password.</p>
          {s.connected && s.user ? (
            <p className="small">Signed in as <strong>{s.user.name}</strong> ({s.user.user_name}) {timeAgo(s.user.signed_in_at)}.{' '}
              <button className="linkish" onClick={() => logout.mutate()} disabled={logout.isPending}>Sign out of Blackboard</button></p>
          ) : <p className="small">Not signed in. SPARK asks when you add or update a course.</p>}

          <h3>2. Your browser's Blackboard sign-in</h3>
          <p className="small muted">For sites that sign in through single sign-on (Microsoft, Okta, Shibboleth and so on), or if the
            password sign-in doesn't work. SPARK uses Blackboard through the tab you're signed in to, so it never sees your password
            or keeps a session.</p>
          <ol className="small howto">
            <li>Drag this to your bookmarks bar: <BookmarkletLink bbUrl={s.url} /><br />
              <span className="muted">Safari, or no bookmarks bar? Copy the bookmark address and save it as a new bookmark's address.
                If you change the Blackboard address or SPARK's port, make the bookmark again.</span></li>
            <li>When SPARK asks you to, open Blackboard, sign in, and click the bookmark. A small SPARK window opens and connects.</li>
          </ol>
          <p className="small">Browser connection: {bridge
            ? <span className="pill ok">Connected to your Blackboard tab</span>
            : <span className="muted">not connected right now</span>}</p>

          <div className="card-actions">
            <button className="btn" onClick={() => setAdding(true)}>Add a course from Blackboard</button>
          </div>
        </div>
      )}
      {adding && <BlackboardDialog target={{ mode: 'add' }} existing={(courses.data?.courses ?? []).map((c) => c.id)}
                                   onClose={() => { setAdding(false); qc.invalidateQueries({ queryKey: ['bb-settings'] }) }} />}
    </section>
  )
}
