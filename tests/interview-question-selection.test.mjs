import assert from 'node:assert/strict'
import test from 'node:test'
import { pickInterviewQuestions } from '../src/utils/interviewQuestions.js'

test('strict selection uses the interview category, session language and general-position exclusions', () => {
  const catalog = [
    { id: 'technical', category: '专业知识', tags: ['ReAcT'] },
    { id: 'reasoning', category: '逻辑题' },
    { id: 'pressure', category: '压力题' },
    { id: 'english', category: 'General', lang: 'en-US' },
  ]
  for (const [type, lang, expected] of [
    ['structured', 'zh-CN', 'reasoning'], ['pressure', 'zh-CN', 'pressure'], ['semi', 'en-US', 'english'],
  ]) {
    const result = pickInterviewQuestions(catalog, { metadata: { interview_type: type, lang } }, 1)
    assert.deepEqual(result.picked.map(q => q.id), [expected])
    assert.equal(result.notice, null)
  }
})
