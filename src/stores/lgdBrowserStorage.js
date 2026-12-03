import { readPersistedAuth } from './persistedAuth.js'

export const LGD_MEMORY_KEY = 'edgewise.lgd.memory.v1'
export const LGD_HANDOFF_KEY = 'edgewise.context_handoff.lgd_report.v1'

function accountKey(key, userId) {
  return `${key}:${encodeURIComponent(userId)}`
}

export function readLgdData(key, userId = readPersistedAuth()?.user?.id) {
  if (!userId) return null
  try {
    const raw = localStorage.getItem(accountKey(key, userId))
    return raw ? JSON.parse(raw) : null
  } catch {
    return null
  }
}

export function writeLgdData(key, value, token) {
  const account = readPersistedAuth()
  if (!token || token !== account?.accessToken || !account?.user?.id) return
  try {
    localStorage.setItem(accountKey(key, account.user.id), JSON.stringify(value))
  } catch {
    // Allow the current room to continue when browser storage is unavailable.
  }
}
