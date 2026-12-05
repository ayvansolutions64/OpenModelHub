import test from 'node:test'
import assert from 'node:assert/strict'
import {
  buildConversationPayload,
  getModelConversation,
  updateModelConversation,
  prepareModelContext,
  prepareRetryHistory,
} from '../src/utils/conversation.ts'
import type { ChatMessage } from '../src/types/index.ts'

test('buildConversationPayload: correctly appends user message to existing history', () => {
  const history: ChatMessage[] = [
    { role: 'user', content: 'What is Python?' },
    { role: 'assistant', content: 'Python is a programming language.' },
  ]
  const { updatedHistory, isValid } = buildConversationPayload(history, 'Tell me more.')

  assert.equal(isValid, true)
  assert.equal(updatedHistory.length, 3)
  assert.deepEqual(updatedHistory[2], { role: 'user', content: 'Tell me more.' })
  assert.equal(history.length, 2)
})

test('buildConversationPayload: rejects empty or whitespace-only prompts', () => {
  const history: ChatMessage[] = [{ role: 'user', content: 'Hello' }]
  const res1 = buildConversationPayload(history, '')
  assert.equal(res1.isValid, false)
  assert.equal(res1.updatedHistory.length, 1)

  const res2 = buildConversationPayload(history, '   \n  \t ')
  assert.equal(res2.isValid, false)
  assert.equal(res2.updatedHistory.length, 1)
})

test('getModelConversation: returns model messages or empty array for new model', () => {
  const conversations: Record<string, ChatMessage[]> = {
    'qwen2.5:3b': [{ role: 'user', content: 'Hello Qwen' }],
  }

  const qwenMsgs = getModelConversation(conversations, 'qwen2.5:3b')
  assert.equal(qwenMsgs.length, 1)
  assert.equal(qwenMsgs[0].content, 'Hello Qwen')

  const llamaMsgs = getModelConversation(conversations, 'llama3.2:3b')
  assert.deepEqual(llamaMsgs, [])

  const emptyMsgs = getModelConversation(conversations, '')
  assert.deepEqual(emptyMsgs, [])
})

test('updateModelConversation: cleanly isolates conversation history per model', () => {
  const initial: Record<string, ChatMessage[]> = {
    'model-a': [{ role: 'user', content: 'Msg A' }],
  }

  const updated = updateModelConversation(initial, 'model-b', [
    { role: 'user', content: 'Msg B' },
  ])

  assert.equal(initial['model-a'].length, 1)
  assert.equal(initial['model-b'], undefined)
  assert.equal(updated['model-a'].length, 1)
  assert.equal(updated['model-b'].length, 1)
  assert.equal(updated['model-b'][0].content, 'Msg B')
})

test('prepareModelContext: excludes incomplete assistant messages (cancelled, error, streaming)', () => {
  const history: ChatMessage[] = [
    { role: 'user', content: 'Tell me a joke' },
    { role: 'assistant', content: 'Why did the...', status: 'cancelled' },
    { role: 'user', content: 'Write a poem' },
    { role: 'assistant', content: 'Roses are red...', status: 'error' },
    { role: 'user', content: 'Explain physics' },
    { role: 'assistant', content: 'Physics is...', status: 'streaming' },
    { role: 'user', content: 'Final question' },
  ]

  const context = prepareModelContext(history)

  // Incomplete assistant responses must NOT enter model context
  assert.equal(context.length, 4)
  assert.deepEqual(context, [
    { role: 'user', content: 'Tell me a joke' },
    { role: 'user', content: 'Write a poem' },
    { role: 'user', content: 'Explain physics' },
    { role: 'user', content: 'Final question' },
  ])
})

test('prepareModelContext: retains completed and untagged legacy assistant messages', () => {
  const history: ChatMessage[] = [
    { role: 'system', content: 'You are an assistant.' },
    { role: 'user', content: 'What is 2+2?' },
    { role: 'assistant', content: '4', status: 'completed' },
    { role: 'user', content: 'What is 3+3?' },
    { role: 'assistant', content: '6' }, // legacy message without explicit status
  ]

  const context = prepareModelContext(history)

  assert.equal(context.length, 5)
  assert.deepEqual(context, [
    { role: 'system', content: 'You are an assistant.' },
    { role: 'user', content: 'What is 2+2?' },
    { role: 'assistant', content: '4' },
    { role: 'user', content: 'What is 3+3?' },
    { role: 'assistant', content: '6' },
  ])
})

test('prepareModelContext: ignores empty or whitespace-only messages', () => {
  const history: ChatMessage[] = [
    { role: 'user', content: '   ' },
    { role: 'assistant', content: 'Valid', status: 'completed' },
    { role: 'user', content: '' },
  ]

  const context = prepareModelContext(history)
  assert.equal(context.length, 1)
  assert.deepEqual(context[0], { role: 'assistant', content: 'Valid' })
})

test('prepareRetryHistory: cleanly removes incomplete trailing assistant response for retry', () => {
  const historyCancelled: ChatMessage[] = [
    { role: 'user', content: 'Hello' },
    { role: 'assistant', content: 'Hi there', status: 'completed' },
    { role: 'user', content: 'Write code' },
    { role: 'assistant', content: 'def f', status: 'cancelled' },
  ]

  const res1 = prepareRetryHistory(historyCancelled)
  assert.equal(res1.canRetry, true)
  assert.equal(res1.retryHistory.length, 3)
  assert.deepEqual(res1.retryHistory[2], { role: 'user', content: 'Write code' })

  const historyError: ChatMessage[] = [
    { role: 'user', content: 'Hello' },
    { role: 'assistant', content: 'Connection timed out', status: 'error' },
  ]

  const res2 = prepareRetryHistory(historyError)
  assert.equal(res2.canRetry, true)
  assert.equal(res2.retryHistory.length, 1)
  assert.deepEqual(res2.retryHistory[0], { role: 'user', content: 'Hello' })
})

test('prepareRetryHistory: returns canRetry false when ending on completed assistant turn or empty', () => {
  const empty: ChatMessage[] = []
  assert.equal(prepareRetryHistory(empty).canRetry, false)

  const completedHistory: ChatMessage[] = [
    { role: 'user', content: 'Hello' },
    { role: 'assistant', content: 'Hi', status: 'completed' },
  ]
  assert.equal(prepareRetryHistory(completedHistory).canRetry, false)
})
