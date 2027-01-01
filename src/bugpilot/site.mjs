export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url)
    const jwt = request.headers.get('Cf-Access-Jwt-Assertion')
    if (
      url.protocol !== 'https:' ||
      url.host !== env.SITE_HOST ||
      !ctx.access ||
      ctx.access.aud !== env.ACCESS_AUD ||
      !jwt
    ) {
      return new Response(null, { status: 403 })
    }

    // Send only the BugPilot session, Bearer token (for /api/mcp) and the assertion verified again by FastAPI.
    const headers = new Headers({ 'Cf-Access-Jwt-Assertion': jwt })
    for (const key of ['Content-Type', 'Origin', 'Sec-Fetch-Site', 'Accept', 'Authorization']) {
      const value = request.headers.get(key)
      if (value !== null) headers.set(key, value)
    }
    const session = request.headers.get('Cookie')?.match(/(?:^|;\s*)(bugpilot=[\w-]+)(?:;|$)/)
    if (session) headers.set('Cookie', session[1])

    // Fixed-size bodies preserve Content-Length across the VPC fetch. Package uploads
    // are buffered like the rest, so they cap at 100 MiB here (the LAN entry takes 512).
    let body
    if (request.body) {
      const length = request.headers.get('Content-Length')
      if (!length || !/^\d+$/.test(length)) return new Response(null, { status: 411 })
      const limit =
        url.pathname.endsWith('/apk') || url.pathname.endsWith('/ipa')
          ? 100 * 1024 * 1024
          : url.pathname === '/api/mcp'
            ? 16 * 1024 * 1024
            : url.pathname.endsWith('/attachments')
              ? 11 * 1024 * 1024
              : url.pathname === '/api/notify/bot-qr'
                ? 6 * 1024 * 1024
                : 200000
      if (Number(length) > limit) return new Response(null, { status: 413 })
      body = new Uint8Array(await request.arrayBuffer())
      if (body.length !== Number(length)) return new Response(null, { status: 400 })
    }
    // The binding pins the destination to 127.0.0.1:18762; the URL sets Host.
    url.protocol = 'http:'
    return env.BUGPILOT.fetch(url.href, {
      method: request.method,
      headers,
      body,
      redirect: 'manual',
    })
  },
}
