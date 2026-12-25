// The test inbox's Worker (family-test-inbox/inbox.mjs): what it keeps, who it hands it to, and that everybody else is
// told nothing. And where it is (family-stage-test-inbox.tf): no way into Family's accounts, nothing sends from the domain.

import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { describe, it } from 'node:test'
import worker, { accessed, accessHolds, allowed, claimsHold, ISSUER, ours, wasDrawn, whyNot } from '../family-test-inbox/inbox.mjs'

const env = () => {
  const kept = new Map()
  return {
    OPEN: 'yes',
    DOMAIN: 'family-test.example.com',
    LOCAL_PART: 'check',
    SENDER: 'sign-in@family-mail.example.com',
    AUDIENCE: 'https://inbox.example.com',
    REPOSITORY: 'example/app',
    REPOSITORY_ID: '42',
    WORKFLOW: '.github/workflows/family-deletion-check.yml',
    ENVIRONMENT: 'family-stage-test-inbox',
    kept,
    MAIL: {
      put: async (k, v, o) => void kept.set(k, { v, o }),
      get: async (k) => kept.get(k)?.v ?? null,
      delete: async (k) => void kept.delete(k),
      list: async ({ prefix }) => ({
        keys: [...kept.keys()].filter((k) => k.startsWith(prefix)).sort().map((name) => ({ name })),
      }),
    },
  }
}

// Cloudflare's own form, with the domain's policy named after the result.
const PASS =
  'mx.cloudflare.net; dkim=pass header.d=family-mail.example.com; dmarc=pass header.from=family-mail.example.com policy.dmarc=none; spf=pass smtp.mailfrom=bounce@family-mail.example.com'
const mail = ({ verdict = PASS, from = 'Family <sign-in@family-mail.example.com>', above = '', below = '' } = {}) =>
  `${above}Authentication-Results: ${verdict}\r\nFrom: ${from}\r\n${below}Subject: Your code\r\n\r\ncode is 12345678.\r\n`

const arrive = (e, raw, to = 'check+alice-x1@family-test.example.com', rawSize = raw.length) =>
  worker.email({ to, rawSize, raw: new Response(raw).body }, e)

describe('what is kept', () => {
  it('keeps Family’s own mail, for a day', async () => {
    const e = env()
    await arrive(e, mail())
    assert.equal(e.kept.size, 1)
    assert.deepEqual([...e.kept.values()][0].o, { expirationTtl: 86400 })
  })

  it('drops everything else', async () => {
    const forged = 'Authentication-Results: mx.cloudflare.net; dmarc=pass\r\n'
    for (const raw of [
      mail({ from: 'somebody@example.org' }),
      mail({ from: '"sign-in@family-mail.example.com" <somebody@example.org>' }),
      mail({ from: 'sign-in@family-mail.example.com, somebody@example.org' }),
      mail({ below: 'From: somebody@example.org\r\n' }),
      mail({ verdict: 'mx.cloudflare.net; dmarc=fail', below: forged }),
      mail({ verdict: 'mx.example.org; dmarc=pass' }),
      mail({ verdict: 'mx.cloudflare.net; spf=pass' }),
      mail({ verdict: 'mx.cloudflare.net; spf=pass smtp.helo=x dmarc=pass ; dmarc=fail' }),
      mail({ verdict: 'mx.cloudflare.net; dmarc=passed' }),
      mail({ above: 'Authentication-Results: mx.cloudflare.net; dmarc=none\r\n' }),
      mail({ verdict: 'mx.cloudflare.net; dmarc=pass header.from=evil.example policy.dmarc=none' }),
      mail({ below: 'From : a@evil.example\r\n' }),
      'no header end',
    ])
      assert.notEqual(whyNot(raw, env().SENDER), null, raw)
    assert.equal(whyNot(mail(), env().SENDER), null)
    const e = env()
    await arrive(e, mail(), 'other@family-test.example.com')
    await arrive(e, mail(), undefined, 100_001)
    await arrive({ ...e, OPEN: 'no' }, mail())
    assert.equal(e.kept.size, 0)
  })

  it('takes the one address and its +detail forms only', () => {
    for (const good of ['check@family-test.example.com', 'check+zoe-ab1@family-test.example.com'])
      assert.equal(ours(good, env()), true)
    for (const bad of ['checks@family-test.example.com', 'check+a+b@family-test.example.com', 'check+../x@family-test.example.com',
      'check@example.com', 'check@family-test.example.com@x'])
      assert.equal(ours(bad, env()), false, bad)
  })
})

const b64 = (data) => Buffer.from(typeof data === 'string' ? data : JSON.stringify(data)).toString('base64url')
const algorithm = { name: 'RSASSA-PKCS1-v1_5', modulusLength: 2048, publicExponent: new Uint8Array([1, 0, 1]), hash: 'SHA-256' }
const github = await crypto.subtle.generateKey(algorithm, true, ['sign', 'verify'])
const stranger = await crypto.subtle.generateKey(algorithm, true, ['sign', 'verify'])
const jwks = { keys: [{ ...(await crypto.subtle.exportKey('jwk', github.publicKey)), kid: 'k1' }] }
const get = async () => Response.json(jwks)
const claims = () => ({
  iss: ISSUER,
  aud: 'https://inbox.example.com',
  repository: 'example/app',
  repository_id: '42',
  job_workflow_ref: 'example/app/.github/workflows/family-deletion-check.yml@refs/heads/main',
  ref: 'refs/heads/main',
  environment: 'family-stage-test-inbox',
  exp: Math.floor(Date.now() / 1000) + 300,
})
const token = async (changed = {}, { key = github.privateKey, alg = 'RS256' } = {}) => {
  const signed = `${b64({ alg, kid: 'k1' })}.${b64({ ...claims(), ...changed })}`
  const signature = await crypto.subtle.sign('RSASSA-PKCS1-v1_5', key, new TextEncoder().encode(signed))
  return `${signed}.${Buffer.from(signature).toString('base64url')}`
}

describe('who is given it', () => {
  it('takes the one workflow’s token', async () => {
    assert.equal(await allowed(await token(), env(), get), true)
  })

  for (const [what, changed] of Object.entries({
    issuer: { iss: 'https://example.com' },
    audience: { aud: 'https://other.example.com' },
    repository: { repository: 'example/other' },
    'repository id': { repository_id: '43' },
    'another workflow': { job_workflow_ref: 'example/app/.github/workflows/ci.yml@refs/heads/main' },
    'the workflow from a branch': { job_workflow_ref: 'example/app/.github/workflows/family-deletion-check.yml@refs/heads/x' },
    ref: { ref: 'refs/pull/1/merge' },
    environment: { environment: 'other' },
    'no environment': { environment: undefined },
    expiry: { exp: Math.floor(Date.now() / 1000) - 1 },
    'no expiry': { exp: undefined },
    'not yet good': { nbf: Math.floor(Date.now() / 1000) + 600 },
  }))
    it(`refuses a wrong ${what}`, async () => {
      assert.equal(claimsHold({ ...claims(), ...changed }, env(), Math.floor(Date.now() / 1000)), false)
      assert.equal(await allowed(await token(changed), env(), get), false)
    })

  it('keeps no key of its own, and waits for nobody else’s fetch', async () => {
    const good = await token()
    assert.equal(await allowed(good, env(), get), true)
    // GitHub takes the key back: the next look opens nothing.
    assert.equal(await allowed(good, env(), async () => Response.json({ keys: [] })), false)
    assert.equal(await allowed(good, env(), async () => new Response(null, { status: 503 })), false)
    // Another request's fetch that never ends holds nobody up.
    void allowed(good, env(), () => new Promise(() => {}))
    assert.equal(await allowed(good, env(), get), true)
  })

  it('refuses a signature that is not GitHub’s, another algorithm and no token', async () => {
    assert.equal(await allowed(await token({}, { key: stranger.privateKey }), env(), get), false)
    assert.equal(await allowed(await token({}, { alg: 'none' }), env(), get), false)
    for (const bad of ['', 'a.b', 'a.b.c', `${await token()}.x`]) assert.equal(await allowed(bad, env(), get), false)
  })

  it('tells everybody else nothing: the same empty 404', async () => {
    const e = env()
    await arrive(e, mail())
    const good = await token()
    const real = globalThis.fetch
    globalThis.fetch = get
    try {
      const to = 'check%2Balice-x1%40family-test.example.com'
      const ask = (path, init = {}, on = e) => worker.fetch(new Request(`https://inbox.example.com${path}`, init), on)
      const auth = { headers: { authorization: `Bearer ${good}` } }
      for (const reply of [
        await ask('/'),
        await ask(`/message?to=${to}`),
        await ask(`/message?to=${to}`, { headers: { authorization: 'Bearer nonsense' } }),
        await ask(`/message?to=${to}`, { ...auth, method: 'POST' }),
        await ask('/message?to=other%40family-test.example.com', auth),
        await ask('/elsewhere', auth),
        await ask(`/message?to=${to}`, auth, { ...e, OPEN: 'no' }),
      ]) {
        assert.equal(reply.status, 404)
        assert.equal(await reply.text(), '')
        assert.deepEqual([...reply.headers], [])
      }
      assert.equal(e.kept.size, 1)
      const given = await (await ask(`/message?to=${to}`, auth)).json()
      assert.match(given.messages[0].raw, /code is 12345678/)
      assert.equal(e.kept.size, 0)
    } finally {
      globalThis.fetch = real
    }
  })
})

describe('the readable host', () => {
  const READ = { READ_HOST: 'read.example.com', ACCESS_TEAM: 'https://team.example.com', ACCESS_AUD: 'a'.repeat(64) }
  const on = () => ({ ...env(), ...READ })
  const drawn = `check+${'ab12'.repeat(8)}@family-test.example.com`
  const now = () => Math.floor(Date.now() / 1000)
  const says = () => ({ iss: READ.ACCESS_TEAM, aud: [READ.ACCESS_AUD], type: 'app', common_name: 'example.access', sub: '', exp: now() + 300 })
  // `claims()` underneath would leave GitHub's in it
  const access = async (changed = {}, key = github.privateKey) => {
    const text = `${b64({ alg: 'RS256', kid: 'k1' })}.${b64({ ...says(), ...changed })}`
    const signature = await crypto.subtle.sign('RSASSA-PKCS1-v1_5', key, new TextEncoder().encode(text))
    return `${text}.${Buffer.from(signature).toString('base64url')}`
  }
  const ask = (e, headers, { host = READ.READ_HOST, path = '/message', method = 'POST', body = { to: drawn } } = {}) =>
    worker.fetch(
      new Request(`https://${host}${path}`, { method, headers, ...(method === 'POST' && { body: typeof body === 'string' ? body : JSON.stringify(body) }) }),
      e, undefined, get)

  it('gives a drawn address’s mail to the agents’ token, once', async () => {
    const e = on()
    await arrive(e, mail(), drawn)
    const headers = { 'cf-access-jwt-assertion': await access() }
    const { messages } = await (await ask(e, headers)).json()
    assert.match(messages[0].raw, /code is 12345678/)
    assert.equal(e.kept.size, 0)
  })

  it('asks Access itself for its keys', async () => {
    let from
    await accessed(await access(), on(), async (url) => ((from = url), Response.json(jwks)))
    assert.equal(from, 'https://team.example.com/cdn-cgi/access/certs')
  })

  for (const [what, changed] of Object.entries({
    issuer: { iss: 'https://other.example.com' },
    audience: { aud: ['b'.repeat(64)] },
    'second audience': { aud: [READ.ACCESS_AUD, 'b'.repeat(64)] },
    'audience that is a word': { aud: READ.ACCESS_AUD },
    'person’s token': { common_name: undefined, email: 'somebody@example.com' },
    'person’s address beside it': { email: 'somebody@example.com' },
    'kind of token': { type: 'org' },
    expiry: { exp: now() - 1 },
    'missing expiry': { exp: undefined },
    'token of tomorrow': { nbf: now() + 86_400 },
  }))
    it(`refuses a wrong ${what}`, async () => {
      assert.equal(accessHolds({ ...says(), ...changed }, on(), now()), false)
      assert.equal(await accessed(await access(changed), on(), get), false)
    })

  it('is empty for everybody else, and neither host takes the other’s way in', async () => {
    const e = on()
    await arrive(e, mail(), drawn)
    await arrive(e, mail(), 'check+alice-x1@family-test.example.com')
    const good = { 'cf-access-jwt-assertion': await access() }
    const githubs = { authorization: `Bearer ${await token()}` }
    for (const reply of [
      await ask(e, {}),
      await ask(e, githubs),
      await ask(e, { 'cf-access-jwt-assertion': await token() }),
      await ask(e, { 'cf-access-jwt-assertion': await access({}, stranger.privateKey) }),
      await ask(e, good, { method: 'GET', path: `/message?to=${encodeURIComponent(drawn)}` }),
      await ask(e, good, { path: '/message?x=1' }),
      await ask(e, good, { path: '/' }),
      // the deletion check's, one that wasn't drawn, and none
      await ask(e, good, { body: { to: 'check+alice-x1@family-test.example.com' } }),
      await ask(e, good, { body: { to: 'check@family-test.example.com' } }),
      await ask(e, good, { body: { to: `${drawn}/` } }),
      await ask(e, good, { body: {} }),
      await ask(e, good, { body: 'null' }),
      await ask(e, good, { body: 'no json' }),
      await ask(e, good, { body: { to: drawn, more: 'x'.repeat(400) } }),
      await ask({ ...e, OPEN: 'no' }, good),
      // the other host doesn't get this way in, also where there is no readable one
      await ask(e, good, { host: 'inbox.example.com' }),
      await ask({ ...e, READ_HOST: '' }, good),
    ]) {
      assert.equal(reply.status, 404)
      assert.equal(await reply.text(), '')
    }
    assert.equal(e.kept.size, 2)
    assert.equal(wasDrawn(drawn.replace('@', '-second@'), e), true)
  })

  it('is behind Access before it is routed, for the agents’ token alone', () => {
    const tf = readFileSync(new URL('../family-stage-test-inbox.tf', import.meta.url), 'utf8')
    const block = (kind) => new RegExp(`^resource "${kind}" "family_stage_test_inbox_read" \\{\\n(.*?)^\\}`, 'ms').exec(tf)[1]
    assert.deepEqual(block('cloudflare_zero_trust_access_application').match(/policy\.\w+\.id/g), ['policy.workers_stage_agents.id'])
    assert.match(block('cloudflare_workers_custom_domain'), /depends_on = \[cloudflare_zero_trust_access_application\.family_stage_test_inbox_read\]/)
  })
})

describe('where it is', () => {
  const tf = readFileSync(new URL('../family-stage-test-inbox.tf', import.meta.url), 'utf8')
    .split('\n')
    .map((line) => line.split('#')[0])
    .join('\n')

  it('holds in Family’s account a recipient’s verification and nothing else, and no AWS right anywhere', () => {
    const family = [...tf.matchAll(/^resource "(\w+)" "\w+" \{\n(?:(?!^\}).)*?provider\s*=\s*aws\.family\b/gms)].map((m) => m[1])
    assert.deepEqual(family, ['aws_sesv2_email_identity', 'aws_sesv2_email_identity_policy'])
    assert.doesNotMatch(tf, /aws_iam_|aws_s3_|aws_lambda_|aws\.staging/)
  })

  it('lets nothing send from the domain', () => {
    assert.match(tf, /Effect\s*=\s*"Deny"/)
    assert.match(tf, /StringNotLike = \{ "ses:FromAddress" = "\*@\$\{local\.family_email_sender\.domain\}" \}/)
  })
})
