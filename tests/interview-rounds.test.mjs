import assert from 'node:assert/strict'
import test from 'node:test'
import { buildDefaultRounds, computeWeightedRoundScore, ROUND_TYPE_OPTIONS } from '../src/utils/interviewRounds.js'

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
