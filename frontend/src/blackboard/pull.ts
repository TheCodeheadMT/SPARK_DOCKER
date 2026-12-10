// Reads a course from Blackboard Learn's REST API and returns the raw responses as a "bundle" for
// SPARK's server, which turns it into gradebook files (backend/spark_api/services/blackboard.py).
//
// `get` is how a REST path is fetched. It's one of two things, chosen in connection.ts:
//   * SPARK's proxy, using the Blackboard session from a password sign-in, or
//   * the bridge to the instructor's own Blackboard tab (bookmarklet), for single sign-on sites.

export type BbGet = (path: string) => Promise<any>   // resolves with the JSON body; rejects with BbHttpError

export class BbHttpError extends Error {
  status: number
  constructor(status: number, path: string, body: unknown) {
    const msg = (body && typeof body === 'object' && 'message' in body) ? String((body as { message: unknown }).message) : ''
    super(`Blackboard answered ${status} for ${path.split('?')[0]}${msg ? `: ${msg}` : ''}`)
    this.status = status
  }
}

const P = '/learn/api/public'
// Course roles that can see the whole gradebook. Students, guests and observers are left out.
const TEACHING_ROLES = new Set(['Instructor', 'TeachingAssistant', 'Grader', 'CourseBuilder'])

export interface BbCourse {
  id: string            // Learn's primary id, e.g. _1234_1
  courseId: string      // the course ID people see, e.g. 202620-CS101
  name: string
  role: string
  term?: string
  created?: string
}

async function all(get: BbGet, path: string): Promise<any[]> {
  const out: any[] = []
  let next: string | null = path
  for (let guard = 0; next && guard < 500; guard++) {
    const body: any = await get(next)
    out.push(...(body?.results ?? []))
    next = body?.paging?.nextPage ?? null
  }
  return out
}

async function optional<T>(p: Promise<T>, fallback: T): Promise<T> {
  try { return await p } catch (e) {
    if (e instanceof BbHttpError && [400, 403, 404].includes(e.status)) return fallback
    throw e
  }
}

/** Run tasks with at most `n` at a time (Blackboard rate-limits bursts). */
async function pool<T>(tasks: (() => Promise<T>)[], n: number, onDone?: () => void): Promise<T[]> {
  const out: T[] = new Array(tasks.length)
  let i = 0
  const worker = async () => {
    while (i < tasks.length) {
      const k = i++
      out[k] = await tasks[k]()
      onDone?.()
    }
  }
  await Promise.all(Array.from({ length: Math.min(n, tasks.length) }, worker))
  return out
}

export async function whoAmI(get: BbGet): Promise<{ id: string; userName: string; name?: { given?: string; family?: string } }> {
  return get(`${P}/v1/users/me`)
}

/** Courses the signed-in user teaches. Sections of a merged course are left out: the parent course has them. */
export async function listTeachingCourses(get: BbGet): Promise<BbCourse[]> {
  const me = await whoAmI(get)
  const rows = await all(get, `${P}/v1/users/${encodeURIComponent(me.id)}/courses?expand=course`)
  return rows
    .filter((m) => TEACHING_ROLES.has(m.courseRoleId) && m.course && !m.course.parentId)
    .map((m) => ({ id: m.course.id, courseId: m.course.courseId, name: m.course.name ?? m.course.courseId,
                   role: m.courseRoleId, term: m.course.termId, created: m.course.created }))
    .sort((a, b) => (b.created ?? '').localeCompare(a.created ?? '') || a.name.localeCompare(b.name))
}

export async function findCourse(get: BbGet, key: { pk?: string | null; code?: string | null }): Promise<any> {
  if (key.pk) {
    try { return await get(`${P}/v3/courses/${encodeURIComponent(key.pk)}`) } catch (e) {
      if (!(e instanceof BbHttpError && e.status === 404) || !key.code) throw e
    }
  }
  return get(`${P}/v3/courses/${encodeURIComponent(`courseId:${key.code}`)}`)
}

export interface Progress { done: number; total: number; step: string }

/** Everything SPARK needs about one course: about 2 requests per gradebook column plus a few more. */
export async function pullCourse(get: BbGet, key: { pk?: string | null; code?: string | null },
                                 onProgress?: (p: Progress) => void) {
  const report = (done: number, total: number, step: string) => onProgress?.({ done, total, step })
  report(0, 1, 'Finding the course')
  const course = await findCourse(get, key)
  const cid = encodeURIComponent(course.id)

  report(0, 1, 'Reading sections and students')
  const [children, memberships, categories, columns] = await Promise.all([
    course.hasChildren === false ? Promise.resolve([]) : optional(all(get, `${P}/v1/courses/${cid}/children?expand=childCourse`), []),
    all(get, `${P}/v1/courses/${cid}/users?expand=user`),
    optional(all(get, `${P}/v1/courses/${cid}/gradebook/categories`), []),
    all(get, `${P}/v2/courses/${cid}/gradebook/columns`),
  ])
  // Older releases don't expand the child course: look each one up for its course ID.
  for (const ch of children) {
    if (!ch.childCourse?.courseId && ch.childCourseId) {
      ch.childCourse = await optional(get(`${P}/v3/courses/${encodeURIComponent(ch.childCourseId)}`), null)
    }
  }
  // If the parent's memberships don't say which section a student is in, read each section's roster.
  if (children.length && !memberships.some((m: any) => m.childCourseId)) {
    for (const ch of children) {
      const pk = ch.childCourseId ?? ch.childCourse?.id
      if (!pk) continue
      const rows = await optional(all(get, `${P}/v1/courses/${encodeURIComponent(pk)}/users?expand=user`), [])
      const inSection = new Set(rows.map((r: any) => r.userId))
      memberships.forEach((m: any) => { if (inSection.has(m.userId) && !m.childCourseId) m.childCourseId = pk })
    }
  }

  const grades: Record<string, any[]> = {}
  const attempts: Record<string, any[]> = {}
  const tasks: (() => Promise<void>)[] = []
  for (const col of columns) {
    const colPath = `${P}/v2/courses/${cid}/gradebook/columns/${encodeURIComponent(col.id)}`
    tasks.push(async () => { grades[col.id] = await all(get, `${colPath}/users`) })
    if (col.grading?.type === 'Attempts') {
      tasks.push(async () => { attempts[col.id] = await optional(all(get, `${colPath}/attempts`), []) })
    }
  }
  let done = 0
  report(0, tasks.length, 'Reading grades and submissions')
  await pool(tasks, 4, () => report(++done, tasks.length, 'Reading grades and submissions'))
  return { course, children, memberships, categories, columns, grades, attempts }
}

export const browserTimeZone = () => {
  try { return Intl.DateTimeFormat().resolvedOptions().timeZone } catch { return 'UTC' }
}
