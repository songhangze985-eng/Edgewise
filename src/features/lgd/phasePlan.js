export const PHASES = [
  { key: 'reading', label: '阅读材料', shortLabel: '审题', defaultSeconds: 90 },
  { key: 'personal_statement', label: '个人陈述', shortLabel: '按序发言', defaultSeconds: 480 },
  { key: 'free_discussion', label: '自由讨论', shortLabel: '自由抢答', defaultSeconds: 600 },
  { key: 'summary_report', label: '总结汇报', shortLabel: '总结汇报', defaultSeconds: 180 },
  { key: 'examiner_followup', label: '考官追问', shortLabel: '考官追问', defaultSeconds: 120 },
]

export function secondsForPhase(plan, phase) {
  const configured = plan?.find(row => row.name === phase)
  return configured?.seconds || PHASES.find(row => row.key === phase)?.defaultSeconds || 0
}

export function nextPhase(phase) {
  const index = PHASES.findIndex(row => row.key === phase)
  if (index < 0) return null
  return PHASES[index + 1]?.key ?? 'completed'
}
