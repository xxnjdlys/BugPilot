import assert from 'node:assert/strict'
import test from 'node:test'
import worker from '../src/bugpilot/site.mjs'

const host = 'sample.test.workers.dev'
const ctx = { access: { aud: 'expected' } }
const headers = { 'Cf-Access-Jwt-Assertion': 'test-assertion' }
const env = {
  SITE_HOST: host,
  ACCESS_AUD: ctx.access.aud,
  BUGPILOT: { fetch: () => assert.fail('unexpected origin request') },
}

test('rejects unprotected, wrong audience, preview and missing JWT requests before connecting', async () => {
  for (const [origin, context, supplied] of [
    [`https://${host}`, {}, headers],
    [`https://${host}`, { access: { aud: 'other' } }, headers],
    [`https://preview.${host}`, ctx, headers],
    [`http://${host}`, ctx, headers],
    [`https://${host}`, ctx, {}],
  ]) {
    const request = new Request(origin, { headers: supplied })
    assert.equal((await worker.fetch(request, env, context)).status, 403)
  }
})

test('forwards to the fixed binding without forwarding Access cookies or following redirects', async () => {
  const origin = `https://${host}`
  const body = JSON.stringify({ description: '页面显示错误' })
  const request = new Request(`${origin}/api/projects/A/bugs?x=2`, {
    method: 'POST',
    body,
    headers: {
      ...headers,
      Origin: origin,
      Cookie: 'CF_Authorization=unused; bugpilot=a_1-b; other=unused',
      'Sec-Fetch-Site': 'same-origin',
      'Content-Type': 'application/json',
      'Content-Length': String(Buffer.byteLength(body)),
      'X-Forwarded-Host': 'other.test',
    },
  })
  const binding = {
    async fetch(url, init) {
      assert.equal(url, `http://${host}/api/projects/A/bugs?x=2`)
      assert.equal(init.redirect, 'manual')
      assert.equal(init.method, 'POST')
      assert.equal(init.headers.get('cookie'), 'bugpilot=a_1-b')
      assert.equal(init.headers.get('x-forwarded-host'), null)
      assert.equal(init.headers.get('cf-access-jwt-assertion'), 'test-assertion')
      assert.equal(init.headers.get('origin'), origin)
      assert.equal(init.headers.get('sec-fetch-site'), 'same-origin')
      assert.equal(new TextDecoder().decode(init.body), body)
      return new Response(null, { status: 201 })
    },
  }
  assert.equal((await worker.fetch(request, { ...env, BUGPILOT: binding }, ctx)).status, 201)
})

test('rejects missing, mismatched or oversized request lengths', async () => {
  for (const [length, status] of [
    [null, 411],
    ['2', 400],
    ['200001', 413],
  ]) {
    const request = new Request(`https://${host}/api/login`, { method: 'POST', headers, body: 'x' })
    if (length) request.headers.set('Content-Length', length)
    assert.equal((await worker.fetch(request, env, ctx)).status, status)
  }
})

test('package uploads pass through the external entry up to 100 MiB and no further', async () => {
  const origin = `https://${host}`
  for (const path of ['/api/projects/P0003/apk', '/api/projects/P0003/ipa']) {
    const send = (length) => {
      const request = new Request(`${origin}${path}`, {
        method: 'POST',
        headers: {
          ...headers,
          Origin: origin,
          'Sec-Fetch-Site': 'same-origin',
          'Content-Type': 'application/octet-stream',
          'Content-Length': String(length),
        },
        body: 'x'.repeat(length),
      })
      return worker.fetch(request, env, ctx)
    }
    assert.equal((await send(100 * 1024 * 1024 + 1)).status, 413)
    // Inside the cap the bytes reach the binding unchanged, with the same method and headers.
    const request = new Request(`${origin}${path}`, {
      method: 'POST',
      headers: {
        ...headers,
        Origin: origin,
        Cookie: 'bugpilot=a_1-b',
        'Sec-Fetch-Site': 'same-origin',
        'Content-Type': 'application/octet-stream',
        'Content-Length': '4',
      },
      body: 'PKG!',
    })
    const binding = {
      async fetch(url, init) {
        assert.equal(url, `http://${host}${path}`)
        assert.equal(init.method, 'POST')
        assert.equal(init.headers.get('cookie'), 'bugpilot=a_1-b')
        assert.equal(new TextDecoder().decode(init.body), 'PKG!')
        return new Response('{"token":"t"}', { status: 200 })
      },
    }
    assert.equal((await worker.fetch(request, { ...env, BUGPILOT: binding }, ctx)).status, 200)
  }
})

test('passes a WeChat QR response through untouched: no GET path whitelist, upstream headers and bytes as sent', async () => {
  const origin = `https://${host}`
  const path = '/api/projects/P0002/bugs/38/previews/101/qr?t=2026-12-20T14%3A32%3A00%2B08%3A00'
  const png = new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10, 0, 1, 2, 3])
  const request = new Request(`${origin}${path}`, { headers })
  const binding = {
    async fetch(url, init) {
      assert.equal(url, `http://${host}${path}`)
      assert.equal(init.method, 'GET')
      return new Response(png, {
        status: 200,
        headers: {
          'Content-Type': 'image/png',
          'Cache-Control': 'private, no-store',
          'X-Content-Type-Options': 'nosniff',
        },
      })
    },
  }
  const response = await worker.fetch(request, { ...env, BUGPILOT: binding }, ctx)
  assert.equal(response.status, 200)
  assert.match(response.headers.get('content-type') ?? '', /^image\/png/)
  assert.equal(response.headers.get('cache-control'), 'private, no-store')
  assert.equal(response.headers.get('x-content-type-options'), 'nosniff')
  assert.deepEqual(new Uint8Array(await response.arrayBuffer()), png)
  // A run that is not ready stays the upstream's 404, with the same headers.
  const missing = new Request(`${origin}/api/projects/P0002/bugs/38/previews/102/qr`, { headers })
  const gone = {
    async fetch() {
      return new Response('{"detail":"预览运行不存在或未就绪"}', {
        status: 404,
        headers: {
          'Content-Type': 'application/json',
          'Cache-Control': 'private, no-store',
          'X-Content-Type-Options': 'nosniff',
        },
      })
    },
  }
  const refused = await worker.fetch(missing, { ...env, BUGPILOT: gone }, ctx)
  assert.equal(refused.status, 404)
  assert.equal(refused.headers.get('cache-control'), 'private, no-store')
  assert.equal(refused.headers.get('x-content-type-options'), 'nosniff')
})

test('forwards Authorization Bearer header and allows up to 16 MiB on /api/mcp', async () => {
  const origin = `https://${host}`
  const payload = JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'ping', params: {} })
  const request = new Request(`${origin}/api/mcp`, {
    method: 'POST',
    body: payload,
    headers: {
      ...headers,
      Authorization: 'Bearer invite-code-fixture',
      'Content-Type': 'application/json',
      'Content-Length': String(Buffer.byteLength(payload)),
    },
  })
  const binding = {
    async fetch(url, init) {
      assert.equal(url, `http://${host}/api/mcp`)
      assert.equal(init.headers.get('authorization'), 'Bearer invite-code-fixture')
      assert.equal(init.headers.get('cf-access-jwt-assertion'), 'test-assertion')
      return new Response('{"jsonrpc":"2.0","id":1,"result":{}}', { status: 200 })
    },
  }
  assert.equal((await worker.fetch(request, { ...env, BUGPILOT: binding }, ctx)).status, 200)

  // Payloads larger than 200 KB (e.g. screenshot Base64) pass on /api/mcp up to 16 MiB, and reject above 16 MiB.
  const mediumLen = 300_000
  const mediumReq = new Request(`${origin}/api/mcp`, {
    method: 'POST',
    body: 'a'.repeat(mediumLen),
    headers: {
      ...headers,
      Authorization: 'Bearer invite-code-fixture',
      'Content-Type': 'application/json',
      'Content-Length': String(mediumLen),
    },
  })
  assert.equal(
    (
      await worker.fetch(
        mediumReq,
        { ...env, BUGPILOT: { async fetch() { return new Response('{}', { status: 200 }) } } },
        ctx,
      )
    ).status,
    200,
  )

  const tooBig = 16 * 1024 * 1024 + 1
  const bigReq = new Request(`${origin}/api/mcp`, {
    method: 'POST',
    body: 'a'.repeat(tooBig),
    headers: {
      ...headers,
      Authorization: 'Bearer invite-code-fixture',
      'Content-Type': 'application/json',
      'Content-Length': String(tooBig),
    },
  })
  assert.equal((await worker.fetch(bigReq, env, ctx)).status, 413)
})
