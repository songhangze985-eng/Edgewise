import rules from '../../backend/app/data/interview_rounds.json' with { type: 'json' }

export const DEFAULT_ROUND_NAMES = rules.default_names
export const DEFAULT_MIX = rules.default_mix
export const ROUND_TYPE_OPTIONS = rules.types
export const ROUND_COUNT_OPTIONS = Array.from({ length: rules.max_rounds }, (_, i) => i + 1)
export const DEFAULT_ROUND_TYPE = rules.default_type
export const MAX_QUESTIONS_PER_ROUND = rules.max_questions_per_round
export const MAX_MIX_WEIGHT = rules.max_mix_weight

export function isOpenQuestionType(type) {
  return rules.open_question_types.includes(type)
}

export function indexedRoundQuestions(rounds) {
  return (rounds || []).flatMap((round, roundIndex) =>
    (round.questions || []).map((question, questionIndex) => ({ ...question, roundIndex, questionIndex })),
  )
}

export function firstUnansweredIndex(questions) {
  return questions.findIndex((question) => !String(question.answer || '').trim())
}

export function isCaseOnlyRounds(rounds) {
  if (!rounds?.length) return false
  return rounds.every((r) => r.type === 'case' || r.type === 'system_design')
}

export function buildDefaultRounds(count = rules.default_round_count) {
  return Array.from({ length: count }, (_, i) => ({
    name: DEFAULT_ROUND_NAMES[i] || `第 ${i + 1} 轮`,
    question_count: rules.default_question_count,
    mix: { ...DEFAULT_MIX },
    type: DEFAULT_ROUND_TYPE,
    reverse_qa: false,
  }))
}

/** Weighted final score from completed rounds (equal weights by default). */
export function computeWeightedRoundScore(rounds, weights = rules.score_weights) {
  if (!rounds?.length) return null
  let totalW = 0
  let weighted = 0
  rounds.forEach((r, i) => {
    if (typeof r.score !== 'number') return
    const w = weights[i] ?? weights[weights.length - 1] ?? 1
    totalW += w
    weighted += w * r.score
  })
  if (!totalW) return null
  return Math.round((weighted / totalW) * 10) / 10
}

export function averageLogicalityFromRounds(rounds) {
  const totals = []
  for (const rnd of rounds || []) {
    for (const q of rnd.questions || []) {
      const t = q.logic_score?.total
      if (typeof t === 'number') totals.push(t)
    }
  }
  if (!totals.length) return 0
  return Math.round(totals.reduce((a, b) => a + b, 0) / totals.length)
}

export const LOGIC_DIMENSION_LABELS = {
  structure: '结构完整',
  contribution: '个人贡献',
  evidence: '证据具体',
  causality: '因果连贯',
  relevance: '切题程度',
}
