import assert from 'node:assert/strict'
import test from 'node:test'
import { createBrowserSpeechRecognizer } from '../src/utils/browserSpeech.js'

test('speech recognition preserves individual final segments and interim text', t => {
  assert.equal(createBrowserSpeechRecognizer(), null)
  let native
  globalThis.window = { webkitSpeechRecognition: class {
    constructor() { native = this }
    start() {}
  } }
  t.after(() => { delete globalThis.window })
  const chunks = []
  let result
  const recognizer = createBrowserSpeechRecognizer({
    onFinalChunk: text => chunks.push(text),
    onResult: value => { result = value },
  })
  assert.equal(recognizer.start(), true)
  const entry = (transcript, isFinal) => Object.assign([{ transcript }], { isFinal })
  const event = { resultIndex: 1, results: [entry('previous', true), entry('A', true), entry(' ', true), entry('B', true), entry('C', false)] }
  native.onresult(event)
  assert.deepEqual(chunks, ['A', 'B'])
  assert.deepEqual(result, { finalChunk: 'A B', interimChunk: 'C', rawEvent: event })
})
