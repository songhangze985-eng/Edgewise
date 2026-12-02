import assert from 'node:assert/strict'
import test from 'node:test'
import api from '../src/api/client.js'
import { getSavedQuestionTitles } from '../src/api/questions.js'

test('restore single questions through detail and ordered lists through the owner catalog', async t => {
  const original = api.defaults.adapter
  t.after(() => { api.defaults.adapter = original })
  const calls = []
  api.defaults.adapter = async config => {
    calls.push([config.url, config.params])
    const data = config.url === '/questions'
      ? [{ id: 'b', title: '乙' }, { id: 'a', title: '甲' }]
      : { id: 'unlisted', title: '专属题文' }
    return { status: 200, data, headers: {}, config }
  }
  assert.deepEqual(await getSavedQuestionTitles(undefined), [])
  assert.deepEqual(await getSavedQuestionTitles(['unlisted']), ['专属题文'])
  assert.deepEqual(await getSavedQuestionTitles(['a', 'removed', 'b', 'a']), ['甲', '乙', '甲'])
  assert.deepEqual(calls, [['/questions/unlisted', undefined], ['/questions', { scope: 'mine' }]])
})

test('a missing saved question allows reselection and a failed read propagates', async t => {
  const original = api.defaults.adapter
  t.after(() => { api.defaults.adapter = original })
  for (const status of [404, 503]) {
    const error = Object.assign(new Error('read failed'), { response: { status } })
    api.defaults.adapter = async () => { throw error }
    if (status === 404) assert.deepEqual(await getSavedQuestionTitles(['removed']), [])
    else await assert.rejects(getSavedQuestionTitles(['existing']), e => e === error)
  }
})
