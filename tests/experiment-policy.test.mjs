import assert from 'node:assert/strict'
import test from 'node:test'
import { creatorSeriesVariant, useArmPolicy } from '../src/config/experiment.js'

test('factor assignments preserve revision mode, follow-up cap and creator content', () => {
  for (const [arm, mode, layers, variant] of [
    [null, 'optional', 3, 'complementary'],
    ['00', 'demo', 0, 'conclusion'],
    ['01', 'active', 1, 'conclusion'],
    ['10', 'demo', 0, 'complementary'],
    ['11', 'active', 1, 'complementary'],
  ]) {
    const assignment = { arm }
    const policy = useArmPolicy(assignment)
    assert.deepEqual([policy.revisionParticipationMode(), policy.followupMaxLayers(), creatorSeriesVariant(assignment)],
      [mode, layers, variant])
    assert.equal(policy.isForced('tts'), false)
    assert.equal(policy.referralIncentiveForced(), Boolean(arm))
  }
})
