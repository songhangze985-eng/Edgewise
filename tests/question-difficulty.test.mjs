import assert from 'node:assert/strict'
import test from 'node:test'
import { QUESTION_DIFFICULTY_LABELS, questionDifficultyCode } from '../src/utils/questionDifficulty.js'
import { pickInterviewQuestions } from '../src/utils/interviewQuestions.js'

test('catalog selection accepts session codes, stored labels and custom difficulty', () => {
  const questions = ['简单', '中等', '困难', '自定义'].map(difficulty => ({
    id: difficulty, difficulty, category: '行为题', title: '项目复盘',
  }))
  for (const [value, expected] of [['easy', '简单'], ['medium', '中等'], ['hard', '困难'], ['困难', '困难'], ['自定义', '自定义']]) {
    const result = pickInterviewQuestions(questions, { difficulty: value }, 1)
    assert.deepEqual(result.picked.map(question => question.id), [expected])
    assert.equal(result.notice, null)
  }
})

test('catalog filter order and question-to-session codes preserve the existing labels', () => {
  const labels = Object.values(QUESTION_DIFFICULTY_LABELS)
  assert.deepEqual(labels, ['简单', '中等', '困难'])
  assert.deepEqual(labels.map(questionDifficultyCode), ['easy', 'medium', 'hard'])
  assert.equal(questionDifficultyCode('自定义'), undefined)
  assert.equal(questionDifficultyCode('hard'), undefined)
})
