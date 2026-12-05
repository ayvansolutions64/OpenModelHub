import test from 'node:test'
import assert from 'node:assert/strict'
import { processSSEBuffer, consumeSSEStream } from '../src/utils/sse.ts'

test('processSSEBuffer: handles complete single delta event', () => {
  const deltas: string[] = []
  const buffer = 'event: delta\ndata: {"content": "Hello"}\n\n'

  const remaining = processSSEBuffer(buffer, {
    onDelta: (text) => deltas.push(text),
    onDone: () => {},
    onError: () => {},
  })

  assert.equal(remaining, '')
  assert.deepEqual(deltas, ['Hello'])
})

test('processSSEBuffer: handles multiple SSE events in a single network chunk', () => {
  const deltas: string[] = []
  let doneData: { done: boolean } | null = null

  const chunk =
    'event: delta\ndata: {"content": "Hello"}\n\n' +
    'event: delta\ndata: {"content": " world"}\n\n' +
    'event: done\ndata: {"done": true, "model": "test-model"}\n\n'

  const remaining = processSSEBuffer(chunk, {
    onDelta: (text) => deltas.push(text),
    onDone: (d) => {
      doneData = d
    },
    onError: () => {},
  })

  assert.equal(remaining, '')
  assert.deepEqual(deltas, ['Hello', ' world'])
  assert.deepEqual(doneData, { done: true, model: 'test-model' })
})

test('processSSEBuffer: retains partial trailing frame in buffer when event boundary is split', () => {
  const deltas: string[] = []
  const firstChunk = 'event: delta\ndata: {"content": "Part 1"}\n\nevent: delta\ndata: {"con'

  const remaining1 = processSSEBuffer(firstChunk, {
    onDelta: (text) => deltas.push(text),
    onDone: () => {},
    onError: () => {},
  })

  assert.equal(remaining1, 'event: delta\ndata: {"con')
  assert.deepEqual(deltas, ['Part 1'])

  // Second chunk arrives completing the frame
  const secondChunk = remaining1 + 'tent": "Part 2"}\n\n'
  const remaining2 = processSSEBuffer(secondChunk, {
    onDelta: (text) => deltas.push(text),
    onDone: () => {},
    onError: () => {},
  })

  assert.equal(remaining2, '')
  assert.deepEqual(deltas, ['Part 1', 'Part 2'])
})

test('processSSEBuffer: handles error events correctly', () => {
  let errorReceived = ''
  const chunk = 'event: error\ndata: {"error": "Ollama engine overloaded"}\n\n'

  const remaining = processSSEBuffer(chunk, {
    onDelta: () => {},
    onDone: () => {},
    onError: (err) => {
      errorReceived = err
    },
  })

  assert.equal(remaining, '')
  assert.equal(errorReceived, 'Ollama engine overloaded')
})

test('consumeSSEStream: handles streams with split UTF-8 multi-byte characters', async () => {
  // Emoji '🚀' is encoded in UTF-8 as 4 bytes: 0xF0, 0x9F, 0x99, 0x80
  const encoder = new TextEncoder()
  const fullPayload = 'event: delta\ndata: {"content": "Rocket 🚀"}\n\nevent: done\ndata: {"done": true}\n\n'
  const fullBytes = encoder.encode(fullPayload)

  const splitIndex = fullPayload.indexOf('Rocket ') + 7 + 2 // 2 bytes into the 4-byte emoji
  const chunk1 = fullBytes.slice(0, splitIndex)
  const chunk2 = fullBytes.slice(splitIndex)

  let readCount = 0
  const fakeStream = new ReadableStream<Uint8Array>({
    pull(controller) {
      if (readCount === 0) {
        controller.enqueue(chunk1)
        readCount++
      } else if (readCount === 1) {
        controller.enqueue(chunk2)
        readCount++
      } else {
        controller.close()
      }
    },
  })

  const deltas: string[] = []
  let completed = false

  await consumeSSEStream(fakeStream.getReader(), {
    onDelta: (text) => deltas.push(text),
    onDone: () => {
      completed = true
    },
    onError: (err) => assert.fail(`Unexpected error: ${err}`),
  })

  assert.equal(completed, true)
  assert.equal(deltas.join(''), 'Rocket 🚀')
})

test('consumeSSEStream: cleanly exits on AbortError without triggering onError', async () => {
  const encoder = new TextEncoder()
  let errorTriggered = false
  let deltasCount = 0

  const fakeStream = new ReadableStream<Uint8Array>({
    pull(controller) {
      controller.enqueue(encoder.encode('event: delta\ndata: {"content": "First token"}\n\n'))
      const abortErr = new Error('The user aborted a request.')
      abortErr.name = 'AbortError'
      controller.error(abortErr)
    },
  })

  await consumeSSEStream(fakeStream.getReader(), {
    onDelta: () => {
      deltasCount++
    },
    onDone: () => {},
    onError: () => {
      errorTriggered = true
    },
  })

  assert.equal(deltasCount, 1)
  assert.equal(errorTriggered, false)
})

test('consumeSSEStream: stops processing further chunks once terminal done event is received', async () => {
  const encoder = new TextEncoder()
  const chunk1 = 'event: delta\ndata: {"content": "Greeting"}\n\nevent: done\ndata: {"done": true}\n\n'
  const chunk2 = 'event: delta\ndata: {"content": "Ghost text that should be ignored"}\n\n'

  let readCount = 0
  const fakeStream = new ReadableStream<Uint8Array>({
    pull(controller) {
      if (readCount === 0) {
        controller.enqueue(encoder.encode(chunk1))
        readCount++
      } else if (readCount === 1) {
        controller.enqueue(encoder.encode(chunk2))
        readCount++
      } else {
        controller.close()
      }
    },
  })

  const deltas: string[] = []
  let doneCount = 0

  await consumeSSEStream(fakeStream.getReader(), {
    onDelta: (text) => deltas.push(text),
    onDone: () => {
      doneCount++
    },
    onError: (err) => assert.fail(`Unexpected error: ${err}`),
  })

  assert.equal(doneCount, 1)
  assert.deepEqual(deltas, ['Greeting'])
})
