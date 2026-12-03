import { useCallback, useLayoutEffect, useRef, useState } from 'react'
import { getErrorMessage } from '../../api/client'
import useAuthStore, { ownsSession } from '../../stores/authStore'
import useSessionStore from '../../stores/sessionStore'

export function useInterviewReport(sessionId) {
  const token = useAuthStore((s) => s.accessToken)
  const completePractice = useSessionStore((s) => s.completePractice)
  const [report, setReport] = useState(null)
  const mounted = useRef(false)
  const pendingOrSaved = useRef(false)

  useLayoutEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])

  const saveReport = useCallback(async (payload) => {
    if (!mounted.current || pendingOrSaved.current || !ownsSession(token)) return
    pendingOrSaved.current = true
    setReport({ status: 'saving' })
    try {
      const saved = sessionId === 'new' || await completePractice(sessionId, payload, token)
      if (!mounted.current || !ownsSession(token)) return
      if (!saved) throw new Error('保存面试结果失败')
      setReport({ status: 'saved' })
      return true
    } catch (err) {
      pendingOrSaved.current = false
      if (mounted.current && ownsSession(token)) {
        setReport({ status: 'failed', payload, error: getErrorMessage(err, '保存面试结果失败') })
      }
    }
  }, [completePractice, sessionId, token])

  return { report, saveReport }
}
