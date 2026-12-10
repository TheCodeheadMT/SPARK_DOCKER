// The browser bridge, for Blackboard sites that sign in through single sign-on.
//
//   Blackboard tab ──postMessage──> SPARK bridge window ──BroadcastChannel──> SPARK tab(s)
//   (bookmarklet: makes the REST        (/blackboard-bridge, opened         (pull.ts asks for REST
//    calls with the instructor's         by the bookmarklet)                  paths through bridgeGet)
//    own Blackboard session)
//
// The Blackboard password never touches SPARK, and SPARK never holds the Blackboard session: every
// call is made by the Blackboard tab itself, and only while the bridge window is open. Both ends check
// origins: the bookmarklet only answers the SPARK address it was made for, the bridge only listens to
// the Blackboard address in Settings, and only read-only calls to the public REST API are passed on.

import { BbHttpError, type BbGet } from './pull'

export const CHANNEL = 'spark-blackboard-bridge'
export const BRIDGE_PATH = '/blackboard-bridge'

type Msg =
  | { type: 'ping' } | { type: 'pong'; up: boolean; bb: string }
  | { type: 'up'; bb: string } | { type: 'down' }
  | { type: 'get'; id: string; path: string }
  | { type: 'res'; id: string; status: number; body: unknown }

const channel = () => new BroadcastChannel(CHANNEL)

/** Is a bridge window connected to a Blackboard tab right now? Resolves within `ms`. */
export function bridgeUp(ms = 600): Promise<boolean> {
  return new Promise((resolve) => {
    const ch = channel()
    const done = (v: boolean) => { clearTimeout(t); ch.close(); resolve(v) }
    const t = setTimeout(() => done(false), ms)
    ch.onmessage = (e: MessageEvent<Msg>) => { if (e.data.type === 'pong' && e.data.up) done(true) }
    ch.postMessage({ type: 'ping' } satisfies Msg)
  })
}

/** Call `onChange(true)` when a bridge connects and `onChange(false)` when it goes away. Returns a stop function. */
export function watchBridge(onChange: (up: boolean) => void): () => void {
  const ch = channel()
  ch.onmessage = (e: MessageEvent<Msg>) => {
    if (e.data.type === 'up' || (e.data.type === 'pong' && e.data.up)) onChange(true)
    if (e.data.type === 'down') onChange(false)
  }
  ch.postMessage({ type: 'ping' } satisfies Msg)
  return () => ch.close()
}

/** A REST call made by the instructor's Blackboard tab, through the bridge window. */
export const bridgeGet: BbGet = (path) => new Promise((resolve, reject) => {
  const ch = channel()
  const id = Math.random().toString(36).slice(2) + Date.now().toString(36)
  const t = setTimeout(() => { ch.close(); reject(new BbHttpError(0, path, { message: 'no answer from the Blackboard tab (is the SPARK window still open?)' })) }, 60_000)
  ch.onmessage = (e: MessageEvent<Msg>) => {
    const m = e.data
    if (m.type !== 'res' || m.id !== id) return
    clearTimeout(t)
    ch.close()
    if (m.status >= 200 && m.status < 300) resolve(m.body)
    else reject(new BbHttpError(m.status, path, m.body ?? { message: m.status === 0 ? 'the Blackboard tab could not make the request' : '' }))
  }
  ch.postMessage({ type: 'get', id, path } satisfies Msg)
})

/** The bridge window's side: relay between the Blackboard tab (bookmarklet) and SPARK tabs. */
export function runBridge(bbOrigin: string, onState: (s: { up: boolean; served: number }) => void): () => void {
  const ch = channel()
  let bb: Window | null = null
  let served = 0
  const up = () => !!bb && !bb.closed
  const onWindow = (e: MessageEvent) => {
    if (e.origin !== bbOrigin || !e.data || typeof e.data !== 'object') return
    const m = e.data as { spark?: string; id?: string; status?: number; body?: unknown }
    if (m.spark === 'bb-hello' && e.source) {
      bb = e.source as Window
      bb.postMessage({ spark: 'bb-ready' }, bbOrigin)
      ch.postMessage({ type: 'up', bb: bbOrigin } satisfies Msg)
      onState({ up: true, served })
    } else if (m.spark === 'bb-res' && e.source === bb && typeof m.id === 'string') {
      served++
      ch.postMessage({ type: 'res', id: m.id, status: Number(m.status) || 0, body: m.body ?? null } satisfies Msg)
      onState({ up: true, served })
    }
  }
  ch.onmessage = (e: MessageEvent<Msg>) => {
    const m = e.data
    if (m.type === 'ping') ch.postMessage({ type: 'pong', up: up(), bb: bbOrigin } satisfies Msg)
    if (m.type === 'get') {
      if (!up()) ch.postMessage({ type: 'res', id: m.id, status: 0, body: { message: 'the Blackboard tab was closed' } } satisfies Msg)
      else bb!.postMessage({ spark: 'bb-get', id: m.id, path: m.path }, bbOrigin)
    }
  }
  // Notice the Blackboard tab closing.
  const timer = setInterval(() => { if (bb && bb.closed) { bb = null; ch.postMessage({ type: 'down' } satisfies Msg); onState({ up: false, served }) } }, 1000)
  const bye = () => ch.postMessage({ type: 'down' } satisfies Msg)
  window.addEventListener('message', onWindow)
  window.addEventListener('pagehide', bye)
  return () => {
    clearInterval(timer)
    window.removeEventListener('message', onWindow)
    window.removeEventListener('pagehide', bye)
    bye()
    ch.close()
  }
}

/** The bookmarklet for one SPARK address and one Blackboard address. Plain ES5: it runs on the Blackboard page. */
export function bookmarklet(sparkOrigin: string, bbOrigin: string): string {
  const S = JSON.stringify(sparkOrigin), B = JSON.stringify(bbOrigin)
  const code = `(function(){var S=${S},B=${B};
if(location.origin!==B){alert('This is the SPARK Blackboard bookmark. Open your Blackboard site ('+B+'), sign in, then click it again.');return}
var g=window.__sparkBridge||(window.__sparkBridge={});
if(g.w&&!g.w.closed&&g.ok){g.w.focus();return}
var w=window.open(S+'${BRIDGE_PATH}','spark_blackboard_bridge','width=480,height=600');
if(!w){alert('Your browser blocked the SPARK window. Allow pop-ups for this site, then click the bookmark again.');return}
g.w=w;g.ok=false;
if(!g.on){g.on=1;window.addEventListener('message',function(e){
if(e.origin!==S||e.source!==g.w)return;var m=e.data||{};
if(m.spark==='bb-ready'){g.ok=true;return}
if(m.spark!=='bb-get')return;
var p=String(m.path||''),r=function(st,b){g.w.postMessage({spark:'bb-res',id:m.id,status:st,body:b},S)};
if(!/^\\/learn\\/api\\/public\\/v[0-9]+\\/[A-Za-z0-9_\\-\\/:.%]+(\\?[A-Za-z0-9_\\-.,:=&%]*)?$/.test(p)||p.indexOf('..')>=0||/%(2f|2e|5c|00)/i.test(p)){r(400,{message:'not allowed'});return}
fetch(p,{credentials:'same-origin',headers:{Accept:'application/json'}}).then(function(x){return x.json().then(function(b){r(x.status,b)},function(){r(x.status,null)})},function(){r(0,null)})})}
var n=0,t=setInterval(function(){if(g.ok||g.w!==w){clearInterval(t);return}
if(++n>40||w.closed){clearInterval(t);if(!w.closed)alert('SPARK could not connect to this Blackboard tab: your browser or Blackboard blocked it. You can still add courses in SPARK by uploading the gradebook exports.');return}
try{w.postMessage({spark:'bb-hello'},S)}catch(x){}},500)})()`
  return 'javascript:' + encodeURIComponent(code.replace(/\n/g, ''))
}
