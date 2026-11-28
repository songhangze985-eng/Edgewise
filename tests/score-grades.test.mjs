import assert from 'node:assert/strict'
import test from 'node:test'
import { formatScoreGrade, scoreGradeLabel, scoreLevel, scoreRankFromValue } from '../src/utils/scoreGrades.js'

test('report labels, ranks and CSS levels agree at each grade boundary', () => {
  for (const [score, level, label, rank] of [
    [69.99, 'low', '待提升', 'C'],
    [70, 'average', '中等', 'B'],
    [79.99, 'average', '中等', 'B'],
    [80, 'good', '良好', 'A'],
    [89.99, 'good', '良好', 'A'],
    ['90', 'excellent', '优秀', 'A+'],
  ]) {
    assert.deepEqual([scoreLevel(score), scoreGradeLabel(score), scoreRankFromValue(score)], [level, label, rank])
    assert.equal(formatScoreGrade(score), label + ' · ' + rank)
  }
  assert.equal(formatScoreGrade(undefined), '—')
  assert.equal(formatScoreGrade(null), '待提升 · C')
})
