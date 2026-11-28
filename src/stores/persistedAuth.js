export const AUTH_STORAGE_KEY = 'edgewise-auth'

export function readPersistedAuth() {
  try {
    const raw = localStorage.getItem(AUTH_STORAGE_KEY)
    return raw ? JSON.parse(raw)?.state ?? null : null
  } catch {
    return null
  }
}

export function readPersistedToken() {
  return readPersistedAuth()?.accessToken || null
}
