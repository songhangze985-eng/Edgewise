import assert from 'node:assert/strict'
import test from 'node:test'
import { createServer } from 'vite'

test('late responses cannot replace the newly signed-in account', async t => {
  const storage = new Map()
  const redirects = []
  const original = Object.getOwnPropertyDescriptor(globalThis, 'localStorage')
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: {
    getItem: key => storage.get(key) ?? null,
    setItem: (key, value) => storage.set(key, value),
    removeItem: key => storage.delete(key),
  } })
  globalThis.window = { localStorage: globalThis.localStorage, location: { pathname: '/profile', search: '', assign: url => redirects.push(url) } }
  t.after(() => {
    delete globalThis.window
    if (original) Object.defineProperty(globalThis, 'localStorage', original)
    else delete globalThis.localStorage
  })
  const server = await createServer({ configFile: false, server: { middlewareMode: true, hmr: false } })
  t.after(() => server.close())
  const { default: store } = await server.ssrLoadModule('/src/stores/authStore.js')
  const { default: api, installResponseHandling } = await server.ssrLoadModule('/src/api/client.js')
  installResponseHandling(store.getState().clearSession)
  const signIn = id => store.setState({ accessToken: id, user: { id }, isAuthenticated: true })

  for (const [action, status] of [['fetchMe', 200], ['fetchMe', 401], ['logout', 200]]) {
    signIn('alice')
    let finish
    const started = new Promise(resolve => {
      api.defaults.adapter = config => new Promise((ok, fail) => {
        assert.equal(config.headers.Authorization, 'Bearer alice')
        finish = () => status === 401
          ? fail(Object.assign(new Error('expired'), { config, response: { status } }))
          : ok({ config, status, data: { id: 'alice' } })
        resolve()
      })
    })
    const request = store.getState()[action]()
    await started
    signIn('bob')
    finish()
    if (status === 401) await assert.rejects(request, /expired/)
    else await request
    assert.equal(store.getState().user?.id, 'bob', action + ' ' + status)
    assert.equal(store.getState().accessToken, 'bob')
    assert.deepEqual(redirects, [])
  }
})
