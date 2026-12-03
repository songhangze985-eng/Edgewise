import api from './client.js'

export function register({ email, password, name }) {
  return api.post('/auth/register', { email, password, name }).then((r) => r.data)
}

export function login({ email, password }) {
  return api.post('/auth/login', { email, password }).then((r) => r.data)
}

export function fetchMe(token) {
  return api.get('/auth/me', { headers: { Authorization: `Bearer ${token}` } }).then((r) => r.data)
}

export function logout(token) {
  return api.post('/auth/logout', undefined, { headers: { Authorization: `Bearer ${token}` } }).then((r) => r.data)
}
