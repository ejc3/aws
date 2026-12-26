// What the practice trial's task runs (family-practice-trial.tf): it asks AWS who it is, with a signed request as any program could send it, and says
// whether AWS names its session after this very task, with the form of AWS's answer and no id. Then it waits, so that a terminal can be opened to it.
import { createHash, createHmac } from 'node:crypto'

const env = process.env
const json = async (url, init) => {
  const r = await fetch(url, { signal: AbortSignal.timeout(10_000), ...init })
  if (!r.ok) throw new Error(`${new URL(url).pathname.split('/')[1] || 'sts'} said ${r.status}`)
  return r.json()
}
const sha = (s) => createHash('sha256').update(s).digest('hex')
const mac = (key, s) => createHmac('sha256', key).update(s).digest()

async function whoAmI(region) {
  const keys = await json(env.AWS_CONTAINER_CREDENTIALS_FULL_URI ?? `http://169.254.170.2${env.AWS_CONTAINER_CREDENTIALS_RELATIVE_URI}`)
  const host = `sts.${region}.amazonaws.com`
  const body = 'Action=GetCallerIdentity&Version=2011-06-15'
  const at = new Date().toISOString().replace(/[-:]|\.\d+/g, '')
  const headers = { 'content-type': 'application/x-www-form-urlencoded', host, 'x-amz-date': at, 'x-amz-security-token': keys.Token }
  const names = Object.keys(headers).sort()
  const scope = `${at.slice(0, 8)}/${region}/sts/aws4_request`
  const canonical = ['POST', '/', '', ...names.map((n) => `${n}:${headers[n]}`), '', names.join(';'), sha(body)].join('\n')
  const key = [region, 'sts', 'aws4_request'].reduce(mac, mac(`AWS4${keys.SecretAccessKey}`, at.slice(0, 8)))
  const signature = mac(key, ['AWS4-HMAC-SHA256', at, scope, sha(canonical)].join('\n')).toString('hex')
  const { host: _, ...sent } = headers
  const said = await json(`https://${host}/`, {
    method: 'POST',
    body,
    redirect: 'error',
    headers: { ...sent, accept: 'application/json', authorization: `AWS4-HMAC-SHA256 Credential=${keys.AccessKeyId}/${scope}, SignedHeaders=${names.join(';')}, Signature=${signature}` },
  })
  return said.GetCallerIdentityResponse.GetCallerIdentityResult.Arn
}

let line
try {
  const { TaskARN } = await json(`${env.ECS_CONTAINER_METADATA_URI_V4}/task`)
  const arn = await whoAmI(TaskARN.split(':')[3])
  const [kind, role, session = '', ...more] = arn.split(':').pop().split('/')
  const itself = session === TaskARN.split('/').pop()
  line = {
    answered: true,
    sessionIsTheTask: kind === 'assumed-role' && more.length === 0 && itself,
    roleIsTheTrials: role === env.TRIAL_ROLE,
    form: [arn.replace(/\d{12}.*$/, '<account>:') + kind, role, itself ? "<the task's id>" : `<${session.length} characters, not the task's id>`, ...more.map(() => '<more>')].join('/'),
  }
} catch (e) {
  line = { answered: false, why: e instanceof Error ? e.message : 'unknown' }
}
console.log(JSON.stringify({ trial: 'family-practice', ...line }))
// A quarter of an hour at most, whoever forgets it.
if (env.TRIAL_WAIT_MS !== '0') setTimeout(() => process.exit(0), Number(env.TRIAL_WAIT_MS ?? 900_000))
