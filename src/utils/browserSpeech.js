import { getSpeechRecognitionCtor } from './device.js'

/**
 * Create a managed browser SpeechRecognition session for 1v1 or LGD rooms.
 */
export function createBrowserSpeechRecognizer({
  lang = 'zh-CN',
  continuous = true,
  interimResults = true,
  onResult,
  onFinalChunk,
  onError,
  onEnd,
} = {}) {
  const Ctor = getSpeechRecognitionCtor()
  if (!Ctor) return null
  const recognition = new Ctor()
  recognition.lang = lang
  recognition.continuous = continuous
  recognition.interimResults = interimResults

  recognition.onresult = (event) => {
    let finalChunk = ''
    let interimChunk = ''
    for (let i = event.resultIndex; i < event.results.length; i += 1) {
      const item = event.results[i]
      const text = item?.[0]?.transcript || ''
      if (item.isFinal) {
        finalChunk += text
        if (text.trim()) onFinalChunk?.(text)
      } else {
        interimChunk += text
      }
    }
    onResult?.({ finalChunk, interimChunk, rawEvent: event })
  }

  recognition.onerror = (event) => {
    onError?.(event)
  }

  recognition.onend = () => {
    onEnd?.()
  }

  return {
    start() {
      try {
        recognition.start()
        return true
      } catch {
        return false
      }
    },
    stop() {
      try {
        recognition.stop()
      } catch {
        /* ignore */
      }
    },
    abort() {
      try {
        recognition.abort()
      } catch {
        /* ignore */
      }
    },
  }
}
