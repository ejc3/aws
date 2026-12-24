// The test inbox's Worker (family-test-inbox/inbox.mjs): what it keeps, who it hands it to, and that everybody else is
// told nothing. And where it is (family-stage-test-inbox.tf): no way into Family's accounts, nothing sends from the domain.

import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { describe, it } from 'node:test'
import worker, { allowed, claimsHold, forgetKeys, ISSUER, ours, whyNot } from '../family-test-inbox/inbox.mjs'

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

  it('believes a key for an hour, and lets everybody wait for the one asking', async () => {
    forgetKeys()
    let asked = 0
    const slow = async () => {
      asked++
      await new Promise((resolve) => setImmediate(resolve))
      return Response.json(jwks)
    }
    const now = Date.now()
    const good = await token()
    assert.deepEqual(await Promise.all([allowed(good, env(), slow, now), allowed(good, env(), slow, now)]), [true, true])
    assert.equal(asked, 1)
    // GitHub takes the key back: an hour later it opens nothing.
    const later = now + 3_600_001
    const long = await token({ exp: Math.floor(later / 1000) + 300 })
    assert.equal(await allowed(long, env(), async () => Response.json({ keys: [] }), later), false)
    forgetKeys()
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
