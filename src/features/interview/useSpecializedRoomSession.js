import { useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { getSession } from '../../api/interview'
import { getErrorMessage } from '../../api/client'

export function useSpecializedRoomSession(sessionId, matchesMode, restore) {
  const navigate = useNavigate()
  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState('')
  const [attempt, setAttempt] = useState(0)

  useEffect(() => {
    const controller = new AbortController()
    const { signal } = controller
    async function load() {
      setLoading(true)
      setLoadError('')
      try {
        const data = await getSession(sessionId, { signal, skipErrorToast: true })
        if (signal.aborted) return
        if (matchesMode(data)) restore(data)
        else navigate(`/interview/room/${sessionId}`, { replace: true })
      } catch (err) {
        if (!signal.aborted) setLoadError(getErrorMessage(err, '加载会话失败'))
      } finally {
        if (!signal.aborted) setLoading(false)
      }
    }
    load()
    return () => controller.abort()
  }, [attempt, matchesMode, navigate, restore, sessionId])

  return { loading, loadError, retry: () => setAttempt(n => n + 1) }
}
