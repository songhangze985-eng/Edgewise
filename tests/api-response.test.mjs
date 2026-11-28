import assert from 'node:assert/strict'
import test from 'node:test'
import api, { installResponseHandling } from '../src/api/client.js'

test('401 clears the session on all pages and preserves the private return URL', async (t) => {
  let resets = 0
  installResponseHandling(() => { resets++ })
  const error = Object.assign(new Error('unauthorized'), { response: { status: 401 } })
  const rejectRequest = () => api.get('/account', { adapter: async () => { throw error } })
  const redirects = []
  globalThis.window = { location: { search: '', assign: value => redirects.push(value) } }
  t.after(() => { delete globalThis.window })
  for (const path of ['/login', '/promo', '/s/one', '/pair/two', '/invite/three', '/org/join/four']) {
    window.location.pathname = path
    await assert.rejects(rejectRequest, e => e === error)
  }
  assert.deepEqual(redirects, [])
  window.location.pathname = '/analytics'
  window.location.search = '?session=1'
  await assert.rejects(rejectRequest, e => e === error)
  assert.deepEqual(redirects, ['/login?redirect=%2Fanalytics%3Fsession%3D1'])
  assert.equal(resets, 7)
})
