#!/usr/bin/env node
/**
 * Fail the build when the panel calls a route the backend does not serve.
 *
 * Nothing currently checks this. The panel is a static bundle, so a typo in a path
 * type-checks fine, builds fine, and shows up as a 404 to the person clicking the
 * button — which is exactly how a "Save permissions" button once looked broken while
 * the endpoint was really just spelled differently.
 *
 * Both sides are read statically so the check runs in the frontend CI job, which has no
 * Python:
 *   - backend: `APIRouter(prefix="/api/x")` plus `@router.get("/y")` in src/soapbot/api
 *   - frontend: every '/api/...' string in webui/src
 *
 * Parameter names differ between the two (`{doc_id}` vs `${id}`), so the comparison is
 * shape-based: path segments that look like parameters collapse to `:p`.
 *
 * Usage: node scripts/check-api-paths.mjs
 */
import { readFileSync, readdirSync, statSync } from 'node:fs'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'

const webuiRoot = fileURLToPath(new URL('..', import.meta.url))
const repoRoot = join(webuiRoot, '..')
const apiDir = join(repoRoot, 'src', 'soapbot', 'api')

/** `{id}` / `${id}` / `:id` all become `:p` so the two sides can be compared. */
function normalise(path) {
  return path
    .replace(/\$\{[^}]*\}/g, ':p')
    .replace(/\{[^}]*\}/g, ':p')
    .replace(/:[A-Za-z_][A-Za-z0-9_]*/g, ':p')
    .replace(/\/+$/, '')
}

function backendRoutes() {
  const routes = new Set()
  for (const name of readdirSync(apiDir)) {
    if (!name.endsWith('.py')) continue
    const text = readFileSync(join(apiDir, name), 'utf8')
    const prefixMatch = text.match(/APIRouter\([^)]*prefix="([^"]*)"/)
    const prefix = prefixMatch ? prefixMatch[1] : ''
    for (const match of text.matchAll(/@router\.(?:get|post|put|patch|delete)\(\s*"([^"]*)"/g)) {
      routes.add(normalise(`${prefix}${match[1]}`))
    }
  }
  // A handful of routes live on the app itself (/api/health, /api/metrics) rather than
  // in a router, because they must answer before the runtime exists.
  const appText = readFileSync(join(repoRoot, 'src', 'soapbot', 'app.py'), 'utf8')
  for (const match of appText.matchAll(/@app\.(?:get|post|put|patch|delete)\(\s*"([^"]*)"/g)) {
    if (match[1].startsWith('/api/')) routes.add(normalise(match[1]))
  }
  return routes
}

function walk(dir, out = []) {
  for (const entry of readdirSync(dir)) {
    const full = join(dir, entry)
    if (statSync(full).isDirectory()) {
      if (entry === 'node_modules' || entry === 'dist') continue
      walk(full, out)
    } else if (/\.(ts|vue)$/.test(entry)) {
      out.push(full)
    }
  }
  return out
}

function frontendPaths() {
  // file -> Set of normalised paths
  const found = new Map()
  for (const file of walk(join(webuiRoot, 'src'))) {
    const text = readFileSync(file, 'utf8')
    // Backtick templates and plain strings. Stop at a quote, a space or a `?`.
    for (const match of text.matchAll(/['"`](\/api\/[^'"`\s?]*)['"`]/g)) {
      const raw = match[1]
      if (!raw.startsWith('/api/')) continue
      const key = normalise(raw)
      if (!found.has(key)) found.set(key, new Set())
      found.get(key).add(file.replace(`${webuiRoot}/`, ''))
    }
  }
  return found
}

/**
 * The other direction, for one family of routes: every answer that sets or clears the
 * session cookie must be one the panel treats as a change of identity (`SESSION_PATHS`
 * in `src/api/client.ts`). The panel keeps every page alive per signed-in account
 * (`src/lib/identity.ts`), and the request layer is what starts a new identity — by
 * looking the request path up in that table, literally and only for POST. A new login
 * endpoint, a renamed one, a path with parameters, or one that moved to another verb
 * would change the cookie and leave the previous account's pages on screen, with
 * nothing failing. So the comparison is on the raw path and verb, exactly as the
 * client matches them; a route this gate cannot express as a literal POST is a failure,
 * not a pass with :p.
 *
 * Read statically like the rest. A route changes the cookie when its handler calls
 * `_set_session` / `_clear_session`, itself or through a helper in the same module
 * that does (`accounts._issue`); the value says which of the two.
 */
function routeDecorators(lines, owner) {
  // `owner` is "router" or "app"; the decorator may wrap over several lines.
  const head = new RegExp(`^@${owner}\\.(get|post|put|patch|delete)\\(`)
  const found = []
  for (let i = 0; i < lines.length; i += 1) {
    const match = lines[i].match(head)
    if (!match) continue
    let text = lines[i]
    let depth = (text.match(/\(/g) || []).length - (text.match(/\)/g) || []).length
    let j = i
    while (depth > 0 && j + 1 < lines.length) {
      j += 1
      text += `\n${lines[j]}`
      depth += (lines[j].match(/\(/g) || []).length - (lines[j].match(/\)/g) || []).length
    }
    const path = text.match(/["']([^"']*)["']/)
    if (path) found.push({ method: match[1], path: path[1], line: i, end: j })
  }
  return found
}

function sessionChangingRoutes() {
  const found = new Map()
  const modules = []
  for (const name of readdirSync(apiDir)) {
    if (!name.endsWith('.py')) continue
    const text = readFileSync(join(apiDir, name), 'utf8')
    const prefixMatch = text.match(/APIRouter\([^)]*prefix="([^"]*)"/)
    modules.push({ text, prefix: prefixMatch ? prefixMatch[1] : '', owner: 'router' })
  }
  // Routes can also hang off the app itself; the client calls them the same way.
  const appText = readFileSync(join(repoRoot, 'src', 'soapbot', 'app.py'), 'utf8')
  modules.push({ text: appText, prefix: '', owner: 'app' })

  for (const { text, prefix, owner } of modules) {
    const lines = text.split('\n')
    const start = owner === 'router' ? /^@router\./ : /^@app\./
    // The lines a route decorator or a def owns: everything up to the next top-level
    // statement. Signatures wrap at column 0 with `)`; decorators stack with their
    // handler's `def` line before any body line.
    const owned = (from) => {
      const body = []
      for (let j = from; j < lines.length; j += 1) {
        const line = lines[j]
        if (start.test(line)) break
        if (line === '' || /^\s/.test(line) || /^\)/.test(line)) {
          body.push(line)
        } else if (
          (/^@/.test(line) || /^(?:async )?def /.test(line)) &&
          body.every((seen) => seen === '' || seen.startsWith('@'))
        ) {
          body.push(line)
        } else {
          break
        }
      }
      return body.join('\n')
    }
    const setters = new Set()
    for (let i = 0; i < lines.length; i += 1) {
      const head = lines[i].match(/^(?:async )?def ([A-Za-z_][A-Za-z0-9_]*)\(/)
      if (head && /_set_session\(|_clear_session\(/.test(owned(i + 1))) setters.add(head[1])
    }
    for (const route of routeDecorators(lines, owner)) {
      // After the whole decorator, however many lines it took, so `owned` starts at
      // the handler and does not stop on the decorator's own continuation lines.
      const chunk = owned(route.end + 1)
      const direct = /_set_session\(|_clear_session\(/.test(chunk)
      const viaHelper = [...setters].some((fn) => new RegExp(`\\b${fn}\\(`).test(chunk))
      if (!direct && !viaHelper) continue
      found.set(`${prefix}${route.path}`, {
        signedOut: /_clear_session\(/.test(chunk),
        method: route.method,
      })
    }
  }
  return found
}

/** What `client.ts` declares: path -> whether its answer ends the session. */
function declaredSessionPaths() {
  const text = readFileSync(join(webuiRoot, 'src', 'api', 'client.ts'), 'utf8')
  const block = text.match(/const SESSION_PATHS = new Map<string, boolean>\(\[([\s\S]*?)\n\]\)/)
  if (!block) return null
  const declared = new Map()
  for (const match of block[1].matchAll(/\[\s*'(\/api\/[^']+)'\s*,\s*(true|false)\s*,?\s*\]/g)) {
    declared.set(match[1], match[2] === 'true')
  }
  return declared
}

const routes = backendRoutes()
const calls = frontendPaths()

if (routes.size === 0) {
  console.error('could not read any backend routes — did src/soapbot/api move?')
  process.exit(1)
}

const missing = []
for (const [path, files] of calls) {
  // A prefix match is allowed only when it ends at a path boundary: the panel builds
  // some URLs by appending a value, and those already normalise to `:p`.
  if (routes.has(path)) continue
  const looksDynamic = [...routes].some((route) => route.startsWith(`${path}:p`))
  if (looksDynamic) continue
  missing.push(`${path}  (in ${[...files].slice(0, 2).join(', ')})`)
}

if (missing.length) {
  console.error(`the panel calls ${missing.length} route(s) the API does not serve:`)
  for (const item of missing) console.error(`  - ${item}`)
  process.exit(1)
}

// `/api/auth/refresh` sets a cookie for the same account: not a change of identity.
const SAME_IDENTITY = new Set(['/api/auth/refresh'])
const sessionRoutes = sessionChangingRoutes()
const declared = declaredSessionPaths()
if (sessionRoutes.size === 0 || declared === null) {
  console.error(
    'could not read the session-changing routes or SESSION_PATHS — did api/ or client.ts move?',
  )
  process.exit(1)
}
// The client matches `SESSION_PATHS` on the literal path and only on POST. A route
// with parameters, another verb, or a table entry with `:p` in it would pass a
// normalised comparison while never matching at runtime — refuse to pretend.
const inexpressible = []
for (const [path, route] of sessionRoutes) {
  if (path.includes('{') || path.includes(':')) {
    inexpressible.push(`${path}  has path parameters; SESSION_PATHS matches a literal path`)
  }
  if (route.method !== 'post') {
    inexpressible.push(`${path}  is a ${route.method.toUpperCase()} route; the client watches POST only`)
  }
}
for (const [path] of declared) {
  if (path.includes('{') || path.includes(':') || path.includes('?')) {
    inexpressible.push(`${path}  in SESSION_PATHS is not a literal path; request() would never match it`)
  }
}
const untracked = [...sessionRoutes].filter(([path]) => !SAME_IDENTITY.has(path) && !declared.has(path))
const gone = [...declared].filter(([path]) => !sessionRoutes.has(path))
const wrongWay = [...declared].filter(
  ([path, signedOut]) => sessionRoutes.has(path) && sessionRoutes.get(path).signedOut !== signedOut,
)
if (inexpressible.length || untracked.length || gone.length || wrongWay.length) {
  console.error('the panel does not treat every session-changing answer as a change of identity:')
  for (const item of inexpressible) console.error(`  - ${item}`)
  for (const [path] of untracked) console.error(`  - ${path}  sets or clears the cookie but is not in SESSION_PATHS`)
  for (const [path] of gone) console.error(`  - ${path}  is in SESSION_PATHS but no longer changes the cookie`)
  for (const [path, signedOut] of wrongWay) {
    console.error(`  - ${path}  is in SESSION_PATHS as signedOut=${signedOut}, the server does the other`)
  }
  process.exit(1)
}

console.log(
  `api paths ok: ${calls.size} called, ${routes.size} served; ` +
    `session-changing answers tracked: ${declared.size}`,
)
