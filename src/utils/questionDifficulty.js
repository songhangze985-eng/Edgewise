import labels from '../../backend/app/data/question_difficulty.json' with { type: 'json' }

export const QUESTION_DIFFICULTY_LABELS = labels

const codesByLabel = new Map(Object.entries(labels).map(([code, label]) => [label, code]))

export function questionDifficultyCode(label) {
  return codesByLabel.get(label)
}
