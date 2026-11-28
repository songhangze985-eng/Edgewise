import { useCallback, useEffect, useRef, useState } from 'react'
import { createBrowserSpeechRecognizer } from '../utils/browserSpeech.js'
import { isWebSpeechAvailable } from '../utils/device'

/**
 * Browser Speech-to-Text hook using the native Web Speech API.
 */
export default function useSpeechToText({ lang = 'zh-CN', onTranscript, onFinalChunk, onError } = {}) {
  const [supported] = useState(() => isWebSpeechAvailable())
  const [listening, setListening] = useState(false)
  const recognitionRef = useRef(null)
  const finalRef = useRef('')

  const stop = useCallback(() => {
    recognitionRef.current?.stop()
    setListening(false)
  }, [])

  const start = useCallback(() => {
    const recognition = createBrowserSpeechRecognizer({
      lang,
      onFinalChunk,
      onResult({ finalChunk, interimChunk }) {
        finalRef.current += finalChunk
        onTranscript?.(finalRef.current + interimChunk)
      },
      onError() {
        onError?.()
        setListening(false)
      },
      onEnd: () => setListening(false),
    })
    if (!recognition) return false
    finalRef.current = ''
    recognitionRef.current = recognition
    const started = recognition.start()
    setListening(started)
    return started
  }, [lang, onError, onFinalChunk, onTranscript])

  const toggle = useCallback(() => {
    if (listening) {
      stop()
      return true
    }
    return start()
  }, [listening, start, stop])

  useEffect(() => () => recognitionRef.current?.abort(), [])

  return { supported, listening, start, stop, toggle }
}
