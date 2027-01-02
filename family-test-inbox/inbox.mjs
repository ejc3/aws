// The mailbox that Family's account deletion check reads its sign-in codes from (family-stage-test-inbox.tf,
// dolphin-labs-hq/dolphin-labs#8360).
//
// email(): Cloudflare Email Routing hands it every message to the one address (and its +detail forms). It keeps a
// message only from Family's own sender with DMARC passed, for a day at most (KV expiry). Everything else is dropped.
//
// fetch(): GET /message?to=<address>, with a GitHub Actions OIDC token of one workflow file on dolphin-labs' `main`,
// gives the kept messages to that address, newest first, and deletes them. Every other request, and every wrong
// token, gets the same empty 404.
//
// On a host of its own (READ_HOST), all of it behind Cloudflare Access with our agents' token alone, a second way in: POST /message
// {"to": "<address>"} gives and deletes the same, for addresses of the drawn form alone (scripts/family-identity-stage-key.mjs), never
// for the deletion check's. The Worker checks Access's own token there, so a hole in Access opens nothing. Neither host takes the
// other's token. No address is ever in a URL there.
//
// OPEN is not "yes": nothing is kept and everything is 404.
//
// Production's (family-production-test-inbox.tf) is a second Worker of this file with settings and a store of its own, for the
// made-up people of the trial before the first household. READER is "access": it keeps the code alone and nothing else of the
// message, for ten minutes, and GET /code?to=<address> gives it, once, to the one pass whose id is PASS, behind Cloudflare
// Access. It checks Access's own token itself, so without Access in front of it nobody gets anything.

const DAY = 86_400
// As long as a code is good.
const CODE_S = 600
const MOST_BYTES = 100_000
export const ISSUER = 'https://token.actions.githubusercontent.com'
const JWKS = `${ISSUER}/.well-known/jwks`

const nothing = () => new Response(null, { status: 404 })

/** Whether `address` is this inbox's: <local>@<domain> or <local>+<detail>@<domain>. */
export function ours(address, env) {
  const [local, domain, more] = address.split('@')
  if (more !== undefined || domain !== env.DOMAIN) return false
  const [name, ...detail] = local.split('+')
  return (
    name === env.LOCAL_PART && detail.length <= 1 && detail.every((d) => /^[a-z0-9-]{1,40}$/.test(d))
  )
}

/**
 * Why a raw message is not taken for Family's, in a word that says nothing of it; null when it is. It is Family's when its
 * one From line is the sender, and the first Authentication-Results field, Cloudflare's own (it prepends it before the
 * Worker runs), says DMARC passed for the sender's domain. A later field of that name is whatever the sender wrote.
 */
export function whyNot(raw, sender) {
  const gap = /\r?\n\r?\n/.exec(raw)
  if (!gap) return 'headers'
  const head = raw.slice(0, gap.index).replace(/\r?\n[ \t]+/g, ' ')
  const fields = (name) =>
    // A space before the colon is still that header.
    [...head.matchAll(new RegExp(`^${name}[ \\t]*:[ \\t]*(.*)$`, 'gim'))].map((m) => m[1].trim())
  const from = fields('from')
  if (from.length !== 1) return 'from-count'
  const address = (/^[^<>,]*<([^<>,]*)>$/.exec(from[0])?.[1] ?? from[0]).toLowerCase()
  if (address !== sender.toLowerCase()) return 'from'
  const [server, ...results] = (fields('authentication-results')[0] ?? '').split(';').map((r) => r.trim())
  if (server !== 'mx.cloudflare.net') return 'no-verdict'
  // Its own results only: `policy.dmarc=` further along a result is a property of it, not another one.
  const dmarc = results.filter((r) => /^dmarc=/i.test(r))
  if (dmarc.length !== 1 || !/^dmarc=pass(\s|$)/i.test(dmarc[0])) return 'dmarc'
  const domain = address.slice(address.indexOf('@') + 1)
  const judged = /(?:^|\s)header\.from=([^\s;]+)/i.exec(dmarc[0])?.[1]?.toLowerCase()
  return judged === domain ? null : 'dmarc-domain'
}

/**
 * The one code in a message, as the key service writes it: eight digits, or four times four letters and digits. Null for none or for
 * two different ones: then nobody can say which it is.
 */
export function codeIn(raw) {
  const gap = /\r?\n\r?\n/.exec(raw)
  if (!gap) return null
  let text = raw.slice(gap.index + gap[0].length)
  if (/^content-transfer-encoding[ \t]*:[ \t]*base64/im.test(raw.slice(0, gap.index)))
    try {
      text = atob(text.replace(/\s+/g, ''))
    } catch {
      return null
    }
  // quoted-printable breaks a long line with "=" at its end
  const found = new Set(
    text.replace(/=\r?\n/g, '').match(/\b(?:\d{8}|[2-9A-HJKMNP-TV-Z]{4}(?:-[2-9A-HJKMNP-TV-Z]{4}){3})\b/g) ?? [],
  )
  return found.size === 1 ? [...found][0] : null
}

const bytes = (text) =>
  Uint8Array.from(atob(text.replace(/-/g, '+').replace(/_/g, '/')), (c) => c.charCodeAt(0))
const part = (text) => JSON.parse(new TextDecoder().decode(bytes(text)))

/** Whether `address` is one that was drawn for a rehearsal: 32 random letters and digits, which nobody guesses. */
export const wasDrawn = (address, env) =>
  ours(address, env) && /^[^+]+\+[a-z0-9]{32}(-second)?@/.test(address)

/**
 * What Access's token must say at the readable host: for this one application, of a service token and not of a person. As in
 * passHolds, the application stands in a service token as a plain text, and in a person's as a list.
 */
export function accessHolds(claims, env, nowS) {
  return (
    claims.iss === env.ACCESS_TEAM &&
    !!env.ACCESS_AUD &&
    (Array.isArray(claims.aud) && claims.aud.length === 1 ? claims.aud[0] : claims.aud) === env.ACCESS_AUD &&
    claims.type === 'app' &&
    typeof claims.common_name === 'string' &&
    claims.common_name.length > 0 &&
    claims.email === undefined &&
    typeof claims.exp === 'number' &&
    claims.exp > nowS &&
    (claims.nbf === undefined || claims.nbf <= nowS + 60)
  )
}

/** What a token must say. Each line is one refusal (scripts/test-family-test-inbox.mjs). */
export function claimsHold(claims, env, nowS) {
  return (
    claims.iss === ISSUER &&
    claims.aud === env.AUDIENCE &&
    claims.repository === env.REPOSITORY &&
    claims.repository_id === env.REPOSITORY_ID &&
    claims.job_workflow_ref === `${env.REPOSITORY}/${env.WORKFLOW}@refs/heads/main` &&
    claims.ref === 'refs/heads/main' &&
    claims.environment === env.ENVIRONMENT &&
    typeof claims.exp === 'number' &&
    claims.exp > nowS &&
    (claims.nbf === undefined || claims.nbf <= nowS + 60)
  )
}

/**
 * What Access's token must say: from our team, for this application alone, and by that one pass. A person's has no common_name.
 * The application stands in a pass's token as a plain text, and in a person's as a list.
 */
export function passHolds(claims, env, nowS) {
  return (
    claims.iss === env.TEAM &&
    !!env.AUDIENCE &&
    (Array.isArray(claims.aud) && claims.aud.length === 1 ? claims.aud[0] : claims.aud) === env.AUDIENCE &&
    !!env.PASS &&
    claims.common_name === env.PASS &&
    typeof claims.exp === 'number' &&
    claims.exp > nowS &&
    (claims.nbf === undefined || claims.nbf <= nowS + 60)
  )
}

/**
 * The signing key of that id, from `jwks`. Cloudflare's cache holds the answer for five minutes, so nothing is kept or
 * shared between requests here: a fetch belongs to the request that began it, and one whose caller hangs up never ends.
 */
async function keyOf(jwks, kid, get) {
  const reply = await get(jwks, { cf: { cacheEverything: true, cacheTtlByStatus: { '200-299': 300, '400-599': 0 } } })
  return reply.ok ? (await reply.json()).keys.find((k) => k.kid === kid) : undefined
}

/** The GET's token: GitHub's of the one workflow, or in production the one pass's from Access. */
export const allowed = (token, env, get, now) =>
  env.READER === 'access'
    ? signed(token, `${env.TEAM}/cdn-cgi/access/certs`, passHolds, env, get, now)
    : signed(token, JWKS, claimsHold, env, get, now)
/** Access's token for the readable host. */
export const accessed = (token, env, get, now) =>
  signed(token, `${env.ACCESS_TEAM}/cdn-cgi/access/certs`, accessHolds, env, get, now)

async function signed(token, jwks, holds, env, get = fetch, now = Date.now()) {
  try {
    const [head, body, signature, more] = token.split('.')
    if (!signature || more !== undefined) return false
    const { alg, kid } = part(head)
    // The claims first: a stranger's token never makes the Worker fetch anything.
    if (alg !== 'RS256' || !holds(part(body), env, Math.floor(now / 1000))) return false
    const jwk = await keyOf(jwks, kid, get)
    if (!jwk) return false
    const algorithm = { name: 'RSASSA-PKCS1-v1_5', hash: 'SHA-256' }
    const key = await crypto.subtle.importKey('jwk', jwk, algorithm, false, ['verify'])
    return crypto.subtle.verify(
      algorithm,
      key,
      bytes(signature),
      new TextEncoder().encode(`${head}.${body}`),
    )
  } catch {
    return false
  }
}

export default {
  async email(message, env) {
    const to = message.to.toLowerCase()
    // A dropped message is logged by the check it failed, never by an address or a word of it.
    const drop = (why) => console.log(`family-test-inbox: dropped (${why})`)
    if (env.OPEN !== 'yes') return drop('closed')
    if (!ours(to, env)) return drop('address')
    if (message.rawSize > MOST_BYTES) return drop('size')
    const raw = await new Response(message.raw).text()
    // One sender, or more with a space between (lights-test-people.tf): each judged whole, by its own domain's verdict.
    const whys = env.SENDER.split(' ').map((sender) => whyNot(raw, sender))
    if (whys.every(Boolean)) return drop(whys.find((w) => w !== 'from') ?? whys[0])
    // Zero-padded milliseconds: keys sort by when they came.
    const key = `${to}/${String(Date.now()).padStart(15, '0')}-${crypto.randomUUID()}`
    if (env.READER !== 'access') return void (await env.MAIL.put(key, raw, { expirationTtl: DAY }))
    const code = codeIn(raw)
    if (!code) return drop('no-code')
    await env.MAIL.put(key, code, { expirationTtl: CODE_S })
  },

  async fetch(request, env, _context, get = fetch) {
    const url = new URL(request.url)
    if (env.READ_HOST && url.hostname === env.READ_HOST) return readable(request, url, env, get)
    const access = env.READER === 'access'
    const token = access
      ? request.headers.get('cf-access-jwt-assertion')
      : /^Bearer ([^ ]+)$/.exec(request.headers.get('authorization') ?? '')?.[1]
    const path = access ? '/code' : '/message'
    if (env.OPEN !== 'yes' || request.method !== 'GET' || url.pathname !== path || !token)
      return nothing()
    if (!(await allowed(token, env, get))) return nothing()
    const to = (url.searchParams.get('to') ?? '').toLowerCase()
    return ours(to, env) ? handOver(to, env) : nothing()
  },
}

/** The readable host's one request. */
async function readable(request, url, env, get) {
  const token = request.headers.get('cf-access-jwt-assertion')
  if (env.OPEN !== 'yes' || request.method !== 'POST' || url.pathname !== '/message' || url.search || !token) return nothing()
  if (!(await accessed(token, env, get))) return nothing()
  const text = await request.text()
  let to
  try {
    to = text.length <= 300 ? JSON.parse(text).to : undefined
  } catch {
    return nothing()
  }
  return typeof to === 'string' && wasDrawn(to, env) ? handOver(to, env) : nothing()
}

/** What is kept for that address, newest first, and gone from here with that. */
async function handOver(to, env) {
  const access = env.READER === 'access'
  const { keys: found } = await env.MAIL.list({ prefix: `${to}/` })
  const messages = []
  for (const { name } of found.reverse()) {
    const raw = await env.MAIL.get(name)
    // Listed and not yet readable (KV takes a moment): left for the next ask.
    if (raw === null) continue
    // An id begins with when it came, in milliseconds.
    messages.push({ id: name.slice(to.length + 1), ...(access ? { code: raw } : { raw }) })
    await env.MAIL.delete(name)
  }
  return Response.json(access ? { codes: messages } : { messages }, { headers: { 'cache-control': 'no-store' } })
}
