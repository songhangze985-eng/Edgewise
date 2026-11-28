import assert from 'node:assert/strict'
import test from 'node:test'
import { nextPhase, secondsForPhase } from '../src/features/lgd/phasePlan.js'
import useLgdStore from '../src/stores/lgdStore.js'

test('the room clock uses the server plan, falls back per phase, and ends after examiner follow-up', () => {
  const state = useLgdStore.getState()
  state.initRoom('topic', 'material', { phases: [{ name: 'free_discussion', seconds: 450 }] })
  for (const [phase, duration] of [
    ['reading', 90], ['personal_statement', 480], ['free_discussion', 450],
    ['summary_report', 180], ['examiner_followup', 120], ['completed', 0],
  ]) {
    const current = useLgdStore.getState()
    assert.equal(current.phase, phase)
    assert.equal(current.remainingSeconds, duration)
    assert.equal(secondsForPhase(current.phasePlan, phase), duration)
    current.tick()
    assert.equal(useLgdStore.getState().remainingSeconds, Math.max(0, duration - 1))
    const next = nextPhase(phase)
    if (next) current.setPhase(next)
  }
  assert.equal(nextPhase('completed'), null)
  assert.equal(nextPhase('lobby'), null)
})
