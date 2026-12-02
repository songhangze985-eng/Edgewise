import api from './client.js'

export function listQuestions(params = {}, config = {}) {
  return api.get('/questions', { ...config, params }).then((r) => r.data)
}

export function getQuestion(questionId, config = {}) {
  return api.get(`/questions/${encodeURIComponent(questionId)}`, config).then((r) => r.data)
}

export async function getSavedQuestionTitles(ids, config = {}) {
  if (!Array.isArray(ids) || !ids.length) return []
  if (ids.length === 1) {
    try {
      const question = await getQuestion(ids[0], { ...config, skipErrorToast: true })
      return question.title ? [question.title] : []
    } catch (error) {
      if (error.response?.status === 404) return []
      throw error
    }
  }

  const catalog = await listQuestions({ scope: 'mine' }, config)
  const titles = new Map(catalog.map(question => [question.id, question.title]))
  return ids.map(id => titles.get(id)).filter(Boolean)
}

export function uploadQuestionsFile(file) {
  const form = new FormData()
  form.append('file', file)
  return api
    .post('/questions/upload', form, {
      headers: { 'Content-Type': 'multipart/form-data' },
      skipErrorToast: true,
    })
    .then((r) => r.data)
}
