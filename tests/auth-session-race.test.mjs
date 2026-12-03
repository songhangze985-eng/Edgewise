import assert from 'node:assert/strict'
import test from 'node:test'
import { createServer } from 'vite'

async function setup(t) {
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

  return { server, store, api, redirects, signIn }
}

test('late responses cannot replace the newly signed-in account', async t => {
  const { store, api, redirects, signIn } = await setup(t)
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

test('account changes clear practice history and isolate pending reads and writes', async t => {
  const { server, api, signIn } = await setup(t)
  const { default: sessions } = await server.ssrLoadModule('/src/stores/sessionStore.js')
  const requests = []
  let release
  const gate = new Promise(resolve => { release = resolve })
  let started
  const pending = new Promise(resolve => { started = resolve })
  let holdAlice = false
  api.defaults.adapter = async config => {
    const owner = config.headers.Authorization
    requests.push([config.url, owner])
    if (holdAlice && owner === 'Bearer alice') {
      started()
      await gate
    }
    const data = config.url.endsWith('/recent-sessions') ? [{ id: owner }] : { id: 'created' }
    return { config, status: 200, data }
  }
  signIn('alice')
  await sessions.getState().refresh()
  assert.equal(sessions.getState().sessions[0].id, 'Bearer alice')
  holdAlice = true
  const read = sessions.getState().refresh()
  const save = sessions.getState().recordAndComplete({ topic: 'Alice practice' })
  await pending
  signIn('bob')
  const visibleAfterSwitch = sessions.getState().sessions
  await sessions.getState().refresh()
  release()
  const [oldHistory, oldCompletion] = await Promise.all([read, save])
  assert.deepEqual(oldHistory, [])
  assert.equal(oldCompletion, null)
  assert.deepEqual(visibleAfterSwitch, [])
  assert.equal(sessions.getState().sessions[0].id, 'Bearer bob')
  assert.ok(requests.some(([url, owner]) => url === '/interview/sessions' && owner === 'Bearer alice'))
  assert.ok(!requests.some(([url]) => url.endsWith('/complete')))
})

test('practice completion belongs to its originating account and survives a history read failure', async t => {
  const { server, api, signIn } = await setup(t)
  const { default: sessions } = await server.ssrLoadModule('/src/stores/sessionStore.js')
  const { completePractice } = sessions.getState()
  signIn('alice')
  const payload = { score: null, transcript: [], metadata: { mode: 'one_way' } }
  let completions = 0
  let release
  let started
  const pending = new Promise(resolve => { started = resolve })
  api.defaults.adapter = async config => {
    if (config.url.endsWith('/complete')) {
      completions++
      assert.equal(config.headers.Authorization, 'Bearer alice')
      assert.deepEqual(JSON.parse(config.data), payload)
      if (completions === 2) {
        await new Promise(resolve => {
          release = resolve
          started()
        })
      }
      return { config, status: 200, data: { id: 'saved' } }
    }
    throw new Error('History is unavailable')
  }

  assert.equal((await completePractice('practice', payload, 'alice')).id, 'saved')
  const save = completePractice('practice', payload, 'alice')
  await pending
  signIn('bob')
  release()
  assert.equal(await save, null)
  assert.equal(await completePractice('practice', payload, 'alice'), null)
  assert.equal(completions, 2)
})

test('an older history refresh cannot roll back a newer result for the same account', async t => {
  const { server, api, signIn } = await setup(t)
  const { default: sessions } = await server.ssrLoadModule('/src/stores/sessionStore.js')
  signIn('alice')
  let release
  let started
  const pending = new Promise(resolve => { started = resolve })
  api.defaults.adapter = async config => {
    if (config.url.endsWith('/overview')) return { config, status: 200, data: {} }
    await new Promise(resolve => {
      release = resolve
      started()
    })
    return { config, status: 200, data: [{ id: 'old' }] }
  }
  const old = sessions.getState().refresh()
  await pending
  api.defaults.adapter = async config => ({
    config, status: 200, data: config.url.endsWith('/recent-sessions') ? [{ id: 'new' }] : {},
  })
  await sessions.getState().refresh()
  release()
  await old
  assert.deepEqual(sessions.getState().sessions.map(session => session.id), ['new'])
  assert.equal(sessions.getState().loading, false)
})

test('coding and assessment follow-up writes use the initiating session', async t => {
  const { server, api, signIn } = await setup(t)
  const { requestForSession } = await server.ssrLoadModule('/src/stores/authStore.js')
  const coding = await server.ssrLoadModule('/src/api/coding.js')
  const assessment = await server.ssrLoadModule('/src/api/assessment.js')
  const cases = [
    [config => coding.patchCodingExplain('practice', { transcript: 'explanation' }, config),
      config => coding.completeCodingSession('practice', config), '/coding/sessions/practice/explain',
      '/coding/sessions/practice/complete'],
    [config => assessment.submitAssessmentAnswer('practice', { section: 'personality', choice: 'A' }, config),
      config => assessment.completeAssessmentSession('practice', config), '/assessment/sessions/practice/answers',
      '/assessment/sessions/practice/complete'],
  ]

  for (const [save, complete, saveUrl, completeUrl] of cases) {
    for (const switched of [false, true]) {
      signIn('alice')
      let release
      let started
      const pending = new Promise(resolve => { started = resolve })
      const writes = []
      api.defaults.adapter = async config => {
        writes.push([config.url, config.headers.Authorization])
        if (config.url === saveUrl) {
          await new Promise(resolve => {
            release = resolve
            started()
          })
        }
        return { config, status: 200, data: { id: 'practice' } }
      }
      const saved = requestForSession('alice', save)
      await pending
      if (switched) signIn('bob')
      release()
      assert.deepEqual(await saved, switched ? null : { id: 'practice' })
      const completed = await requestForSession('alice', complete)
      assert.deepEqual(completed, switched ? null : { id: 'practice' })
      assert.deepEqual(writes, switched ? [[saveUrl, 'Bearer alice']] :
        [[saveUrl, 'Bearer alice'], [completeUrl, 'Bearer alice']])
    }
  }
})

test('new consent scopes can load and submit while old survey requests are outstanding', async t => {
  const { server, store: auth, api } = await setup(t)
  const { default: survey } = await server.ssrLoadModule('/src/stores/surveyStore.js')
  const signIn = (id, cycle) => auth.setState({
    user: { id, researchConsent: { accepted: true, acceptedAt: cycle } },
    accessToken: id + '-token',
    isAuthenticated: true,
  })
  const offer = (id, cycle) => ({
    items: [{ id: 'A1', type: 'single' }], offer_event_id: id + '-' + cycle,
    answer_context: { user_id: id, consent_accepted_at: cycle },
  })
  let nextOffer
  let hold
  const sent = []
  api.defaults.adapter = async config => {
    sent.push(config)
    if (hold) {
      const gate = hold
      hold = null
      gate.started.resolve()
      return { config, status: 200, data: await gate.reply.promise }
    }
    return { config, status: 200, data: nextOffer }
  }

  for (const [action, resolveDuringBobLoad] of [
    ['checkPending', true], ['checkPending', false], ['submitAnswers', false], ['skipAll', false],
  ]) {
    signIn('alice', 'one')
    nextOffer = offer('alice', 'one')
    if (action !== 'checkPending') await survey.getState().checkPending('home')
    const gate = hold = { started: Promise.withResolvers(), reply: Promise.withResolvers() }
    const late = survey.getState()[action](action === 'submitAnswers' ? { A1: 'old' } : undefined)
    await gate.started.promise
    assert.equal(sent.at(-1).headers.Authorization, 'Bearer alice-token')

    signIn('bob', 'two')
    assert.equal(survey.getState().isOpen, false)
    assert.equal(survey.getState().loading || survey.getState().submitting, false, action)
    nextOffer = offer('bob', 'two')
    if (resolveDuringBobLoad) {
      const bob = hold = { started: Promise.withResolvers(), reply: Promise.withResolvers() }
      const pending = survey.getState().checkPending('home')
      await bob.started.promise
      gate.reply.resolve(offer('alice', 'one'))
      await late
      assert.equal(survey.getState().loading, true)
      assert.equal(survey.getState().isOpen, false)
      bob.reply.resolve(nextOffer)
      await pending
    } else {
      await survey.getState().checkPending('home')
    }
    assert.equal(sent.at(-1).headers.Authorization, 'Bearer bob-token')
    assert.equal(survey.getState().offerEventId, 'bob-two')

    // Even returning to the identical account and cycle must invalidate the previous operation.
    signIn('alice', 'one')
    nextOffer = { ...offer('alice', 'one'), offer_event_id: 'new-offer' }
    await survey.getState().checkPending('home')
    gate.reply.resolve(offer('alice', 'one'))
    await late
    assert.equal(survey.getState().offerEventId, 'new-offer', action)
    signIn('alice', 'new-consent')
    assert.equal(survey.getState().isOpen, false)
    const requestsBefore = sent.length
    await survey.getState().submitAnswers({ A1: 'retired-offer' })
    assert.equal(sent.length, requestsBefore)
  }
})

test('survey submission preserves typed values and retries, while skipping dismisses on failure', async t => {
  const { server, api, store: auth } = await setup(t)
  const { default: survey } = await server.ssrLoadModule('/src/stores/surveyStore.js')
  globalThis.window.setTimeout = () => 0
  const answerContext = { user_id: 'alice', consent_accepted_at: 'cycle' }
  auth.setState({ user: { id: 'alice', researchConsent: { accepted: true, acceptedAt: 'cycle' } }, accessToken: 'alice' })
  const items = [{ id: 'rating', type: 'likert7' }, { id: 'text', type: 'single' }, { id: 'empty', type: 'single' }]
  const writes = []
  api.defaults.adapter = async config => {
    if (config.method === 'get') return { config, status: 200, data: { items, answer_context: answerContext, offer_event_id: 'offer' } }
    writes.push(JSON.parse(config.data))
    throw new Error('offline')
  }
  await survey.getState().checkPending('home')
  await survey.getState().submitAnswers({ rating: '4', text: ' yes ', empty: ' ' })
  assert.equal(survey.getState().isOpen, true)
  assert.equal(survey.getState().submitting, false)
  assert.deepEqual(writes[0], { answer_context: answerContext, offer_event_id: 'offer', answers: [
    { item_id: 'rating', value: 4, skipped: false }, { item_id: 'text', value: 'yes', skipped: false },
    { item_id: 'empty', value: null, skipped: true },
  ] })
  await survey.getState().skipAll()
  assert.equal(survey.getState().isOpen, false)
  assert.deepEqual(writes[1].answers, items.map(item => ({ item_id: item.id, value: null, skipped: true })))
})

test('LGD memory and report handoff follow the account across sign-in changes', async t => {
  const { server, store, signIn } = await setup(t)
  localStorage.setItem('edgewise.lgd.memory.v1', JSON.stringify({ last_topic: 'unowned legacy topic' }))
  localStorage.setItem('edgewise.context_handoff.lgd_report.v1', JSON.stringify({
    topic: 'unowned legacy report', behavior_slices: [],
  }))
  const { default: lgd } = await server.ssrLoadModule('/src/stores/lgdStore.js')
  const { saveLgdReportHandoff, loadLgdReportHandoff } = await server.ssrLoadModule('/src/utils/singleInterviewTaxonomy.js')
  assert.equal(lgd.getState().memorySnapshot, null)
  const aliceReport = { topic: 'Alice report', behavior_slices: [] }

  signIn('alice')
  assert.notEqual(loadLgdReportHandoff().topic, 'unowned legacy report')
  lgd.getState().updateMemorySnapshot({ last_topic: 'Alice topic', notes: 'Alice notes' }, 'alice')
  saveLgdReportHandoff(aliceReport, 'alice')
  assert.deepEqual(loadLgdReportHandoff(), aliceReport)

  signIn('bob')
  assert.equal(lgd.getState().memorySnapshot, null)
  assert.notEqual(loadLgdReportHandoff().topic, aliceReport.topic)
  lgd.getState().updateMemorySnapshot({ last_topic: 'Bob topic' }, 'bob')
  lgd.getState().updateMemorySnapshot({ last_topic: 'Late Alice topic' }, 'alice')
  saveLgdReportHandoff(aliceReport, 'alice')
  assert.equal(lgd.getState().memorySnapshot.last_topic, 'Bob topic')
  assert.notEqual(loadLgdReportHandoff().topic, aliceReport.topic)

  store.getState().clearSession()
  assert.equal(lgd.getState().memorySnapshot, null)
  signIn('alice')
  assert.equal(lgd.getState().memorySnapshot.notes, 'Alice notes')
  assert.deepEqual(loadLgdReportHandoff(), aliceReport)
  assert.equal(JSON.parse(localStorage.getItem('edgewise.lgd.memory.v1')).last_topic, 'unowned legacy topic')
  assert.equal(JSON.parse(localStorage.getItem('edgewise.context_handoff.lgd_report.v1')).topic, 'unowned legacy report')
})
