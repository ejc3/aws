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
// OPEN is not "yes": nothing is kept and everything is 404.

const DAY = 86_400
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
 * Whether a raw message is Family's: its one From line is the sender, and the first Authentication-Results field,
 * Cloudflare's own (it prepends it before the Worker runs), says DMARC passed. A later field of that name is whatever
 * the sender wrote.
 */
export function fromFamily(raw, sender) {
  const gap = /\r?\n\r?\n/.exec(raw)
  if (!gap) return false
  const head = raw.slice(0, gap.index).replace(/\r?\n[ \t]+/g, ' ')
  const fields = (name) =>
    [...head.matchAll(new RegExp(`^${name}:[ \\t]*(.*)$`, 'gim'))].map((m) => m[1].trim())
  const from = fields('from')
  if (from.length !== 1) return false
  const address = (/^[^<>,]*<([^<>,]*)>$/.exec(from[0])?.[1] ?? from[0]).toLowerCase()
  if (address !== sender.toLowerCase()) return false
  const verdict = fields('authentication-results')[0] ?? ''
  const [server, ...results] = verdict.split(';').map((part) => part.trim())
  const dmarc = results.filter((r) => /(^|\s)dmarc=/i.test(r))
  return (
    server === 'mx.cloudflare.net' &&
    verdict.toLowerCase().split('dmarc=').length === 2 &&
    dmarc.length === 1 &&
    /^dmarc=pass(\s|$)/i.test(dmarc[0])
  )
}

const bytes = (text) =>
  Uint8Array.from(atob(text.replace(/-/g, '+').replace(/_/g, '/')), (c) => c.charCodeAt(0))
const part = (text) => JSON.parse(new TextDecoder().decode(bytes(text)))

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

let keys = { at: 0, byId: new Map() }
/** GitHub's signing key of that id. Asked again for an unknown one, at most once a minute. */
async function keyOf(kid, get, now) {
  if (!keys.byId.has(kid) && now - keys.at > 60_000) {
    keys = { at: now, byId: keys.byId }
    const reply = await get(JWKS)
    if (reply.ok) keys.byId = new Map((await reply.json()).keys.map((k) => [k.kid, k]))
  }
  return keys.byId.get(kid)
}

export async function allowed(token, env, get = fetch, now = Date.now()) {
  try {
    const [head, body, signature, more] = token.split('.')
    if (!signature || more !== undefined) return false
    const { alg, kid } = part(head)
    // The claims first: a stranger's token never makes the Worker fetch anything.
    if (alg !== 'RS256' || !claimsHold(part(body), env, Math.floor(now / 1000))) return false
    const jwk = await keyOf(kid, get, now)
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
    if (env.OPEN !== 'yes' || !ours(to, env) || message.rawSize > MOST_BYTES) return
    const raw = await new Response(message.raw).text()
    if (!fromFamily(raw, env.SENDER)) return
    // Zero-padded milliseconds: keys sort by when they came.
    const key = `${to}/${String(Date.now()).padStart(15, '0')}-${crypto.randomUUID()}`
    await env.MAIL.put(key, raw, { expirationTtl: DAY })
  },

  async fetch(request, env) {
    const url = new URL(request.url)
    const token = /^Bearer ([^ ]+)$/.exec(request.headers.get('authorization') ?? '')?.[1]
    if (env.OPEN !== 'yes' || request.method !== 'GET' || url.pathname !== '/message' || !token)
      return nothing()
    if (!(await allowed(token, env))) return nothing()
    const to = (url.searchParams.get('to') ?? '').toLowerCase()
    if (!ours(to, env)) return nothing()
    const { keys: found } = await env.MAIL.list({ prefix: `${to}/` })
    const messages = []
    for (const { name } of found.reverse()) {
      const raw = await env.MAIL.get(name)
      if (raw !== null) messages.push({ id: name.slice(to.length + 1), raw })
      await env.MAIL.delete(name)
    }
    return Response.json({ messages }, { headers: { 'cache-control': 'no-store' } })
  },
}
