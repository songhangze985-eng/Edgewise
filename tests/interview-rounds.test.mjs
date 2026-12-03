import assert from 'node:assert/strict'
import test from 'node:test'
import { buildDefaultRounds, computeWeightedRoundScore, firstUnansweredIndex, indexedRoundQuestions, isOpenQuestionType, ROUND_TYPE_OPTIONS } from '../src/utils/interviewRounds.js'

test('lobby round defaults preserve individual mixes and server option IDs', () => {
  const rounds = buildDefaultRounds()
  assert.deepEqual(rounds.map(r => r.name), ['初面 · 综合', '二面 · 专业', '终面 · 综合'])
  assert.deepEqual(rounds[0], {
    name: '初面 · 综合', question_count: 3, type: 'standard', reverse_qa: false,
    mix: { general: 1, resume_specific: 1, professional: 1 },
  })
  rounds[0].mix.general = 0
  assert.equal(rounds[1].mix.general, 1)
  assert.deepEqual(ROUND_TYPE_OPTIONS.map(option => option.id), ['standard', 'hr', 'negotiation', 'case', 'system_design'])
  assert.equal(computeWeightedRoundScore([{ score: 70 }, {}, { score: 90 }]), 80)
  assert.equal(computeWeightedRoundScore([{ score: 70 }, {}, { score: 90 }], [1, 3]), 85)
})

test('resumed questions retain their server coordinates across rounds with missing questions', () => {
  const answer = { id: 'first', title: '首题', answer: '已回答', structured_score: { panel_final: 81 } }
  const rounds = [{ questions: [answer] }, {}, { questions: [{ id: 'second', answer: '  ' }, { id: 'third' }] }]
  const questions = indexedRoundQuestions(rounds)
  assert.deepEqual(questions, [
    { ...answer, roundIndex: 0, questionIndex: 0 },
    { id: 'second', answer: '  ', roundIndex: 2, questionIndex: 0 },
    { id: 'third', roundIndex: 2, questionIndex: 1 },
  ])
  assert.equal(firstUnansweredIndex(questions), 1)
  assert.equal(firstUnansweredIndex(questions.slice(0, 1)), -1)
  assert.deepEqual(indexedRoundQuestions(null), [])
  assert.equal(firstUnansweredIndex([]), -1)
  assert.equal(answer.roundIndex, undefined)
})

test('only general and resume-specific questions use open-answer scoring and feedback', () => {
  for (const type of ['general', 'resume_specific']) assert.equal(isOpenQuestionType(type), true)
  for (const type of ['professional', 'hr', 'structured', 'coding', 'unknown', null, undefined]) {
    assert.equal(isOpenQuestionType(type), false)
  }
})
