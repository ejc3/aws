// The test inbox's Worker (family-test-inbox/inbox.mjs): what it keeps, who it hands it to, and that everybody else is
// told nothing. And where it is (family-stage-test-inbox.tf): no way into Family's accounts, nothing sends from the domain.

import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { describe, it } from 'node:test'
import worker, { allowed, claimsHold, codeIn, ISSUER, ours, passHolds, whyNot } from '../family-test-inbox/inbox.mjs'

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

// Production's, for the trial with made-up people (family-production-test-inbox.tf): the same Worker with other settings.
const TEAM = 'https://team.example.com'
const PASS_ID = 'a1b2.access'
const prod = () => {
  const { REPOSITORY, REPOSITORY_ID, WORKFLOW, ENVIRONMENT, ...e } = env()
  return { ...e, DOMAIN: 'family-smoke.example.com', READER: 'access', TEAM, AUDIENCE: 'aud-1', PASS: PASS_ID }
}
const TO = 'check+alice@family-smoke.example.com'
const passClaims = () => ({
  iss: TEAM,
  aud: 'aud-1', // as Access writes a pass's; a person's is a list
  common_name: PASS_ID,
  exp: Math.floor(Date.now() / 1000) + 300,
})
const pass = async (changed = {}, options) => {
  // without GitHub's claims: only what is said here
  const none = Object.fromEntries(Object.keys(claims()).map((k) => [k, undefined]))
  return token({ ...none, ...passClaims(), ...changed }, options)
}

describe('production’s: the code alone', () => {
  it('finds the one code of a message, however it is encoded', () => {
    const with_ = (text, head = '') => `From: a@b\r\nX-Id: 87654321\r\n${head}\r\n${text}`
    assert.equal(codeIn(with_('Your code is 12345678.\n\nIt works once, for 10 minutes.')), '12345678')
    assert.equal(codeIn(with_('use this:\r\n\r\nAB2C-D3EF-4GHJ-KMNP\r\n')), 'AB2C-D3EF-4GHJ-KMNP')
    assert.equal(codeIn(with_('Your code is 1234=\r\n5678.', 'Content-Transfer-Encoding: quoted-printable\r\n')), '12345678')
    const encoded = btoa('Your code is 12345678.').replace(/(.{10})/g, '$1\r\n')
    assert.equal(codeIn(with_(encoded, 'Content-Transfer-Encoding: base64\r\n')), '12345678')
    // the same one twice is one; two are none, and so is a longer number
    assert.equal(codeIn(with_('12345678 12345678')), '12345678')
    for (const no of ['12345678 and 87654321', 'nothing', '123456789', '1234567'])
      assert.equal(codeIn(with_(no)), null, no)
    assert.equal(codeIn('no header end 12345678'), null)
    assert.equal(codeIn(with_('%%%', 'Content-Transfer-Encoding: base64\r\n')), null)
  })

  it('keeps that and nothing else of the message, for ten minutes, and logs no word of it', async () => {
    const said = []
    const real = console.log
    console.log = (...a) => said.push(a.join(' '))
    try {
      const e = prod()
      await arrive(e, mail(), TO)
      assert.deepEqual([...e.kept.values()], [{ v: '12345678', o: { expirationTtl: 600 } }])
      await arrive(e, mail().replace('12345678', 'none'), TO)
      await arrive(e, mail({ from: 'somebody@example.org' }), TO)
      // staging's people, and anybody else at the domain
      await arrive(e, mail(), 'check+alice@family-test.example.com')
      await arrive(e, mail(), 'alice@family-smoke.example.com')
      await arrive({ ...e, OPEN: undefined }, mail(), TO)
      assert.equal(e.kept.size, 1)
      assert.equal(said.length, 5)
      for (const line of said) assert.doesNotMatch(line, /\d{8}|@|alice/)
    } finally {
      console.log = real
    }
  })

  it('gives it once, to its own pass behind Access, and tells everybody else nothing', async () => {
    const e = prod()
    await arrive(e, mail(), TO)
    const asked = []
    const real = globalThis.fetch
    globalThis.fetch = async (url) => (asked.push(url), get())
    try {
      const ask = async (jwt, path = `/code?to=${encodeURIComponent(TO)}`, on = e, init = {}) =>
        worker.fetch(new Request(`https://inbox.example.com${path}`, { ...init, headers: { ...jwt } }), on)
      const by = (t) => ({ 'cf-access-jwt-assertion': t })
      for (const wrong of [
        {},
        { authorization: `Bearer ${await token()}` },
        by(await token()),
        by('nonsense'),
        by(await pass({}, { key: stranger.privateKey })),
        by(await pass({ iss: 'https://other.example.com' })),
        by(await pass({ aud: ['aud-2'] })),
        by(await pass({ aud: ['aud-1', 'aud-2'] })),
        by(await pass({ aud: 'aud-2' })),
        by(await pass({ aud: undefined })),
        by(await pass({ aud: [] })),
        by(await pass({ aud: [['aud-1']] })),
        // staging's pass, and a person
        by(await pass({ common_name: 'c3d4.access' })),
        by(await pass({ common_name: undefined, email: 'somebody@example.com' })),
        by(await pass({ exp: Math.floor(Date.now() / 1000) - 1 })),
        by(await pass({ exp: undefined })),
      ]) {
        const reply = await ask(wrong)
        assert.deepEqual([reply.status, await reply.text()], [404, ''])
      }
      const good = by(await pass())
      assert.equal((await ask(good, `/message?to=${encodeURIComponent(TO)}`)).status, 404)
      assert.equal((await ask(good, undefined, { ...e, OPEN: 'no' })).status, 404)
      assert.equal((await ask(good, undefined, { ...e, PASS: undefined })).status, 404)
      assert.equal((await ask(good, undefined, e, { method: 'POST' })).status, 404)
      assert.equal(e.kept.size, 1)
      const given = await (await ask(good)).json()
      assert.deepEqual(given.codes.map((c) => c.code), ['12345678'])
      assert.deepEqual(Object.keys(given.codes[0]).sort(), ['code', 'id'])
      assert.deepEqual(await (await ask(good)).json(), { codes: [] })
      assert.ok(asked.length && asked.every((url) => url === `${TEAM}/cdn-cgi/access/certs`))
      // and it opens nothing at staging's
      const stage = env()
      await arrive(stage, mail())
      for (const path of ['/message', '/code'])
        assert.equal((await ask(good, `${path}?to=check%2Balice-x1%40family-test.example.com`, stage)).status, 404)
      assert.equal(stage.kept.size, 1)
    } finally {
      globalThis.fetch = real
    }
  })

  it('asks no pass that was never named', () => {
    const now = Math.floor(Date.now() / 1000)
    assert.equal(passHolds(passClaims(), prod(), now), true)
    assert.equal(passHolds({ ...passClaims(), aud: ['aud-1'] }, prod(), now), true)
    assert.equal(passHolds({ ...passClaims(), aud: undefined }, { ...prod(), AUDIENCE: undefined }, now), false)
    assert.equal(passHolds({ ...passClaims(), common_name: undefined }, { ...prod(), PASS: undefined }, now), false)
    assert.equal(passHolds({ ...passClaims(), common_name: '' }, { ...prod(), PASS: '' }, now), false)
  })
})

describe('where production’s is', () => {
  const tf = readFileSync(new URL('../family-production-test-inbox.tf', import.meta.url), 'utf8')
    .split('\n')
    .map((line) => line.split('#')[0])
    .join('\n')
  const resources = [...tf.matchAll(/^resource "(\w+)" "(\w+)" \{\n((?:(?!^\}).*\n)*)/gm)]

  it('is on for the trial, and once it is off nothing of it exists', () => {
    assert.match(tf, /variable "family_production_test_inbox_enabled" \{\n\s*type\s*=\s*bool\n\s*default\s*=\s*true\n/)
    assert.ok(resources.length >= 14)
    for (const [, type, name, body] of resources)
      assert.match(body, /^\s*count\s*=\s*(3 \* )?local\.family_production_test_inbox_count$/m, `${type}.${name}`)
  })

  it('holds in production’s account a recipient’s verification alone, and lets nothing send from the domain', () => {
    const there = resources.filter(([, , , body]) => /provider\s*=\s*aws\.family_prod\b/.test(body)).map((m) => m[1])
    assert.deepEqual(there, ['aws_sesv2_email_identity', 'aws_sesv2_email_identity_policy'])
    assert.doesNotMatch(tf, /aws_iam_|aws_s3_|aws_lambda_/)
    assert.match(tf, /Effect\s*=\s*"Deny"/)
    assert.match(tf, /StringNotLike = \{ "ses:FromAddress" = "\*@\$\{local\.family_production_sender\.domain\}" \}/)
  })

  it('has one policy in front of it, for its own pass alone, and no bypass', () => {
    assert.equal(resources.filter(([, type]) => type === 'cloudflare_zero_trust_access_policy').length, 1)
    assert.match(tf, /decision\s*=\s*"non_identity"/)
    assert.doesNotMatch(tf, /bypass|everyone|workers_stage_agents\b/)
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
