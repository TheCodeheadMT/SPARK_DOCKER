import { useEffect, useState } from 'react'
import { api, ApiError } from '../api'
import { runBridge } from '../blackboard/bridge'

/** The small window the bookmarklet opens. It relays REST calls between SPARK tabs and the Blackboard tab. */
export default function BlackboardBridgePage() {
  const [bb, setBb] = useState<string | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const [state, setState] = useState({ up: false, served: 0 })

  useEffect(() => {
    document.title = 'SPARK ⇄ Blackboard'
    api.bbSettings().then((s) => {
      if (!s.url) setErr('Set your Blackboard address in SPARK\'s Settings first.')
      else setBb(s.url)
    }).catch((e) => setErr(e instanceof ApiError && e.status === 401
      ? 'Open SPARK and sign in first, then click the bookmark in Blackboard again.' : String(e)))
  }, [])
  useEffect(() => (bb ? runBridge(bb, setState) : undefined), [bb])

  return (
    <main className="bridge-page">
      <h1><span aria-hidden="true">⚡</span> SPARK ⇄ Blackboard</h1>
      {err && <p className="error">{err}</p>}
      {bb && !state.up && <p className="muted" role="status">Connecting to your Blackboard tab ({bb.replace(/^https?:\/\//, '')})…</p>}
      {state.up && (
        <>
          <p className="ok-text" role="status"><strong>Connected.</strong> Go back to the SPARK tab to continue.</p>
          <p className="small muted">Keep this window open while SPARK reads your courses. SPARK uses Blackboard through your Blackboard tab;
            your password and session stay there. Close this window to disconnect.</p>
          {state.served > 0 && <p className="small muted">{state.served} Blackboard requests so far.</p>}
        </>
      )}
      <p className="small muted">This window only passes on read-only requests, and only between SPARK and {bb ?? 'your Blackboard site'}.</p>
    </main>
  )
}
