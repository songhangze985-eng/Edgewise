import api from './client'

export function getOverview(config) {
  return api.get('/dashboard/overview', config).then((r) => r.data)
}

export function getRecentSessions(config) {
  return api.get('/dashboard/recent-sessions', config).then((r) => r.data)
}
