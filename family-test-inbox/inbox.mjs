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

const HOUR = 3_600_000
let keys = { at: 0, byId: new Map(), asking: null }
/**
 * GitHub's signing key of that id. A key is believed for an hour, so one GitHub takes back stops working. Asked again
 * when the hour is over or for an unknown id, at most once a minute, and everybody who needs it waits for the one asking.
 */
async function keyOf(kid, get, now) {
  const stale = now - keys.at > HOUR
  if ((stale || !keys.byId.has(kid)) && !keys.asking && now - (keys.tried ?? 0) > 60_000) {
    keys.tried = now
    keys.asking = (async () => {
      try {
        const reply = await get(JWKS)
        if (!reply.ok) return
        keys.byId = new Map((await reply.json()).keys.map((k) => [k.kid, k]))
        keys.at = now
      } catch {
        // Asked again in a minute.
      } finally {
        keys.asking = null
      }
    })()
  }
  if (keys.asking) await keys.asking
  return now - keys.at > HOUR ? undefined : keys.byId.get(kid)
}

/** For the tests: as a Worker that has only just started. */
export const forgetKeys = () => (keys = { at: 0, byId: new Map(), asking: null })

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
    // A dropped message is logged by the check it failed, never by an address or a word of it.
    const drop = (why) => console.log(`family-test-inbox: dropped (${why})`)
    if (env.OPEN !== 'yes') return drop('closed')
    if (!ours(to, env)) return drop('address')
    if (message.rawSize > MOST_BYTES) return drop('size')
    const raw = await new Response(message.raw).text()
    const why = whyNot(raw, env.SENDER)
    if (why) return drop(why)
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
      // Listed and not yet readable (KV takes a moment): left for the next ask.
      if (raw === null) continue
      messages.push({ id: name.slice(to.length + 1), raw })
      await env.MAIL.delete(name)
    }
    return Response.json({ messages }, { headers: { 'cache-control': 'no-store' } })
  },
}
