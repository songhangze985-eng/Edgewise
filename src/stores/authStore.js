import { create } from 'zustand'
import { persist } from 'zustand/middleware'
import { AUTH_STORAGE_KEY, readPersistedToken } from './persistedAuth.js'
import * as authApi from '../api/auth'
import { getErrorMessage } from '../api/client'

function mapUser(user) {
  if (!user) return null
  return {
    id: user.id,
    email: user.email,
    name: user.name,
    initials: user.initials,
    tier: user.tier,
    tierLabel: user.tier_label,
    credits: user.credits,
    joinDate: user.join_date,
    isAdmin: user.is_admin,
    researchConsent: user.research_consent
      ? {
          accepted: user.research_consent.accepted,
          acceptedAt: user.research_consent.accepted_at,
          withdrawnAt: user.research_consent.withdrawn_at,
          version: user.research_consent.version,
        }
      : null,
    experimentAssignment: user.experiment_assignment || null,
    posttestDueAt: user.posttest_due_at || null,
    followupTaskDueAt: user.followup_task_due_at || null,
    posttestCompletedAt: user.posttest_completed_at || null,
    inviteCode: user.invite_code || null,
    referredBy: user.referred_by || null,
    referralIncentive: user.referral_incentive || null,
  }
}

export function ownsSession(token) {
  return useAuthStore.getState().accessToken === token && readPersistedToken() === token
}

// Keep multi-step writes bound to the account that started the operation.
export async function requestForSession(token, request) {
  if (!token || !ownsSession(token)) return null
  const config = { skipErrorToast: true, headers: { Authorization: `Bearer ${token}` } }
  try {
    const result = await request(config)
    return ownsSession(token) ? result : null
  } catch (error) {
    if (!ownsSession(token)) return null
    throw error
  }
}

async function maybeClaimReferral(token) {
  const { default: useResearchStore } = await import('./researchStore')
  const { claimReferral } = await import('../api/research')
  const code = useResearchStore.getState().pendingReferralCode
  if (!code || !ownsSession(token)) return
  try {
    await claimReferral(code, token)
    if (ownsSession(token) && useResearchStore.getState().pendingReferralCode === code) {
      useResearchStore.setState({ pendingReferralCode: null })
    }
  } catch {
    /* invalid or self-ref — keep UX silent */
  }
}

const useAuthStore = create(
  persist(
    (set, get) => ({
      user: null,
      accessToken: null,
      isAuthenticated: false,

      clearSession() {
        set({ user: null, accessToken: null, isAuthenticated: false })
      },

      async login(email, password) {
        const data = await authApi.login({ email, password })
        set({
          user: mapUser(data.user),
          accessToken: data.access_token,
          isAuthenticated: true,
        })
        await maybeClaimReferral(data.access_token)
        return data.user
      },

      async register(email, password, name) {
        await authApi.register({ email, password, name })
        return get().login(email, password)
      },

      async fetchMe() {
        const token = get().accessToken
        if (!token) {
          if (ownsSession(null)) get().clearSession()
          return null
        }
        try {
          const user = await authApi.fetchMe(token)
          if (!ownsSession(token)) return null
          await maybeClaimReferral(token)
          if (!ownsSession(token)) return null
          set({
            user: mapUser(user),
            isAuthenticated: true,
          })
          return user
        } catch (error) {
          if (ownsSession(token)) get().clearSession()
          throw error
        }
      },

      async logout() {
        const token = get().accessToken
        try {
          if (token) {
            await authApi.logout(token)
          }
        } catch {
          /* ignore logout API errors */
        }
        if (ownsSession(token)) get().clearSession()
        return ownsSession(null)
      },

      updateCredits(delta) {
        set((state) => ({
          user: state.user
            ? { ...state.user, credits: state.user.credits + delta }
            : null,
        }))
      },

      getErrorMessage,
    }),
    {
      name: AUTH_STORAGE_KEY,
      partialize: (state) => ({
        user: state.user,
        accessToken: state.accessToken,
        isAuthenticated: state.isAuthenticated,
      }),
    }
  )
)

export default useAuthStore
