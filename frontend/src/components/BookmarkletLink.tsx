import { useEffect, useRef, useState } from 'react'
import { bookmarklet } from '../blackboard/bridge'

/** The draggable "SPARK ⇄ Blackboard" bookmark. React won't render javascript: links, so the href is set directly. */
export default function BookmarkletLink({ bbUrl }: { bbUrl: string }) {
  const a = useRef<HTMLAnchorElement>(null)
  const [copied, setCopied] = useState(false)
  const code = bookmarklet(window.location.origin, bbUrl)
  useEffect(() => { a.current?.setAttribute('href', code) }, [code])
  const copy = async () => {
    try { await navigator.clipboard.writeText(code); setCopied(true); setTimeout(() => setCopied(false), 2500) } catch { /* no clipboard */ }
  }
  return (
    <span className="bookmarklet-row">
      <a ref={a} className="bookmarklet" onClick={(e) => e.preventDefault()} draggable
         title="Drag this to your bookmarks bar" aria-label="SPARK Blackboard bookmark: drag it to your bookmarks bar">
        ⚡ SPARK ⇄ Blackboard
      </a>
      <button type="button" className="linkish small" onClick={copy}>{copied ? 'Copied' : 'Copy bookmark address'}</button>
    </span>
  )
}
