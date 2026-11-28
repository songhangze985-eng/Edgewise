const grades = {
  excellent: { rank: 'A+', label: '优秀' },
  good: { rank: 'A', label: '良好' },
  average: { rank: 'B', label: '中等' },
  low: { rank: 'C', label: '待提升' },
}

export function scoreLevel(score) {
  if (score >= 90) return 'excellent'
  if (score >= 80) return 'good'
  if (score >= 70) return 'average'
  return 'low'
}

export function scoreRankFromValue(score) {
  return grades[scoreLevel(score)].rank
}

export function scoreGradeLabel(score) {
  return grades[scoreLevel(score)].label
}

export function formatScoreGrade(score) {
  const n = Number(score)
  if (Number.isNaN(n)) return '—'
  const { label, rank } = grades[scoreLevel(n)]
  return `${label} · ${rank}`
}
