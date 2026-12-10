import { api, ApiError } from '../api'
import { bridgeGet, bridgeUp } from './bridge'
import { BbHttpError, type BbGet } from './pull'

/** How SPARK reaches Blackboard: its own session from a password sign-in, or the bridge to the user's Blackboard tab. */
export interface BbConnection { via: 'password' | 'bridge'; get: BbGet }

/** REST calls through SPARK's server, with the Blackboard session from a password sign-in. */
export const proxyGet: BbGet = async (path) => {
  const r = await api.bbProxy(path)
  if (r.status >= 200 && r.status < 300) return r.body
  throw new BbHttpError(r.status, path, r.body)
}

/** True when the error means "sign in to Blackboard (again)". */
export const needsSignIn = (e: unknown) =>
  (e instanceof ApiError && ['not_connected', 'session_expired'].includes(e.reason ?? '')) ||
  (e instanceof BbHttpError && (e.status === 401 || e.status === 0))

/** A connection that works right now, if there is one: a stored password sign-in first, else an open bridge. */
export async function currentConnection(connected: boolean): Promise<BbConnection | null> {
  if (connected) {
    try {
      await proxyGet('/learn/api/public/v1/users/me')
      return { via: 'password', get: proxyGet }
    } catch (e) {
      if (!needsSignIn(e)) throw e
    }
  }
  if (await bridgeUp()) return { via: 'bridge', get: bridgeGet }
  return null
}
