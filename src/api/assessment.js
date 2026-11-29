import api from './client'

export async function createAssessmentSession(config) {
  const { data } = await api.post('/assessment/sessions', undefined, config)
  return data
}

export async function submitAssessmentAnswer(assessmentId, payload, config) {
  const { data } = await api.post(`/assessment/sessions/${assessmentId}/answers`, payload, config)
  return data
}

export async function completeAssessmentSession(assessmentId, config) {
  const { data } = await api.post(`/assessment/sessions/${assessmentId}/complete`, undefined, config)
  return data
}
