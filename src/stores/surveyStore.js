import { create } from 'zustand'
import { fetchSurveyPending, submitSurveyAnswers } from '../api/research'
import { showToast } from './toastStore'
import { getErrorMessage } from '../api/client'
import { activeConsentCycle } from '../research/consent.js'
import { readPersistedToken } from './persistedAuth.js'
import useAuthStore from './authStore'

function activeSurveyAccount() {
  const { user, accessToken } = useAuthStore.getState()
  const cycle = activeConsentCycle(user)
  if (!cycle || !accessToken || readPersistedToken() !== accessToken) return null
  return { user_id: user.id, consent_accepted_at: cycle, token: accessToken }
}

function sameSurveyScope(a, b) {
  return Boolean(a && b && a.user_id === b.user_id && a.consent_accepted_at === b.consent_accepted_at)
}

let scopeGeneration = 0

const useSurveyStore = create((set, get) => {
  async function sendAnswers(answersMap) {
    const { items, submitting, offerEventId, answerContext } = get()
    if (submitting) return
    const account = activeSurveyAccount()
    if (!items.length || !sameSurveyScope(answerContext, account)) {
      get().close()
      return
    }
    const generation = scopeGeneration
    set({ submitting: true })
    const payload = items.map(item => {
      const val = answersMap?.[item.id]
      const hasValue = val !== undefined && val !== null && String(val).trim() !== ''
      return {
        item_id: item.id,
        value: hasValue ? (item.type === 'likert7' ? Number(val) : String(val).trim()) : null,
        skipped: !hasValue,
      }
    })

    try {
      await submitSurveyAnswers(payload, offerEventId, answerContext, account.token)
      if (generation !== scopeGeneration) return
      if (answersMap && sameSurveyScope(answerContext, activeSurveyAccount())) {
        showToast('调研问卷已提交，感谢您的参与！', 'success')
      }
      get().close()
    } catch (err) {
      if (generation !== scopeGeneration) return
      if (answersMap && sameSurveyScope(answerContext, activeSurveyAccount())) {
        showToast(getErrorMessage(err, '提交问卷失败，请稍后重试'), 'error')
      } else {
        get().close()
      }
    } finally {
      if (generation === scopeGeneration) set({ submitting: false })
    }
  }

  return {
    isOpen: false,
    items: [],
    loading: false,
    submitting: false,
    surveyVersion: '',
    blockedReason: null,
    answerContext: null,
    offerEventId: null,

    async checkPending(context) {
      if (get().loading || get().submitting || get().isOpen) return null
      const account = activeSurveyAccount()
      if (!account) return null
      const generation = scopeGeneration
      set({ loading: true })
      try {
        const data = await fetchSurveyPending(context, account.token)
        if (generation !== scopeGeneration || !sameSurveyScope(account, activeSurveyAccount())) return null
        const items = Array.isArray(data?.items) ? data.items : []
        if (items.length && data.offer_event_id && sameSurveyScope(data.answer_context, account)) {
          set({
            isOpen: true,
            items,
            answerContext: data.answer_context,
            offerEventId: data.offer_event_id,
            surveyVersion: data?.survey_version || '',
            blockedReason: data?.blocked_reason || null,
          })
        } else {
          set({ items: [], blockedReason: data?.blocked_reason || null })
        }
        return data
      } catch {
        return null
      } finally {
        if (generation === scopeGeneration) set({ loading: false })
      }
    },

    submitAnswers(answersMap = {}) {
      return sendAnswers(answersMap)
    },

    skipAll() {
      return sendAnswers(null)
    },

    close() {
      set({ isOpen: false, items: [], answerContext: null, offerEventId: null })
    },
  }
})

const unsubscribe = useAuthStore.subscribe((current, previous) => {
  if (current.user?.id === previous.user?.id &&
      activeConsentCycle(current.user) === activeConsentCycle(previous.user) &&
      Boolean(current.accessToken) === Boolean(previous.accessToken)) return
  scopeGeneration++
  useSurveyStore.setState(useSurveyStore.getInitialState())
})
if (import.meta.hot) import.meta.hot.dispose(unsubscribe)

export function triggerSurveyCheck(context) {
  return useSurveyStore.getState().checkPending(context)
}

export default useSurveyStore
