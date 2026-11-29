import api from './client'

export function createCodingSession(payload) {
  return api.post('/coding/sessions', payload).then((r) => r.data)
}

export function recordCodingAttempt(sessionId, payload, config) {
  return api.post(`/coding/sessions/${sessionId}/attempts`, payload, config).then((r) => r.data)
}

export function patchCodingExplain(sessionId, payload, config) {
  return api.patch(`/coding/sessions/${sessionId}/explain`, payload, config).then((r) => r.data)
}

export function completeCodingSession(sessionId, config) {
  return api.post(`/coding/sessions/${sessionId}/complete`, undefined, config).then((r) => r.data)
}
