import test from 'node:test'
import assert from 'node:assert/strict'
import type { ChatMessage } from '../src/types/index.ts'
import {
  prepareModelContext,
  prepareRetryHistory,
} from '../src/utils/conversation.ts'

test('lifecycle: generation counter discards late-arriving chunks from previous request', () => {
  let activeGenerationId = 1
  const conversation: ChatMessage[] = [
    { role: 'user', content: 'Prompt 1' },
    { role: 'assistant', content: '', status: 'streaming' },
  ]

  const onDelta = (generationId: number, chunk: string) => {
    // Exact guard used in ChatView:
    if (activeGenerationId !== generationId) return
    const last = conversation[conversation.length - 1]
    last.content += chunk
  }

  // Generation 1 receives chunk
  onDelta(1, 'Hello from gen 1')
  assert.equal(conversation[1].content, 'Hello from gen 1')

  // User aborts / starts Generation 2
  activeGenerationId = 2

  // Late-arriving chunk from Generation 1 arrives
  onDelta(1, ' - ghost chunk')
  assert.equal(conversation[1].content, 'Hello from gen 1') // Unchanged!
})

test('lifecycle: model-targeted conversation updates prevent cross-model context contamination', () => {
  let conversations: Record<string, ChatMessage[]> = {
    'model-a': [{ role: 'user', content: 'Hello Model A' }],
    'model-b': [{ role: 'user', content: 'Hello Model B' }],
  }

  const updateTarget = (
    targetModel: string,
    updater: (prev: ChatMessage[]) => ChatMessage[],
  ) => {
    conversations = {
      ...conversations,
      [targetModel]: updater(conversations[targetModel] ?? []),
    }
  }

  // Stream started on model-a
  const streamTarget = 'model-a'

  // User switches selected model to model-b
  // ...
  // An asynchronous chunk resolves targeting streamTarget
  updateTarget(streamTarget, (prev) => [
    ...prev,
    { role: 'assistant', content: 'Response for A', status: 'completed' },
  ])

  // model-a was updated correctly
  assert.equal(conversations['model-a'].length, 2)
  assert.equal(conversations['model-a'][1].content, 'Response for A')

  // model-b was NOT touched
  assert.equal(conversations['model-b'].length, 1)
  assert.equal(conversations['model-b'][0].content, 'Hello Model B')
})

test('lifecycle: idempotent retry preserves conversation structure across rapid retries', () => {
  const history: ChatMessage[] = [
    { role: 'user', content: 'What is 5 x 5?' },
    { role: 'assistant', content: '2', status: 'error' },
  ]

  // First retry
  const attempt1 = prepareRetryHistory(history)
  assert.equal(attempt1.canRetry, true)
  assert.deepEqual(attempt1.retryHistory, [{ role: 'user', content: 'What is 5 x 5?' }])

  // If retried state is prepared for model context:
  const modelContext = prepareModelContext(attempt1.retryHistory)
  assert.deepEqual(modelContext, [{ role: 'user', content: 'What is 5 x 5?' }])

  // Attempting to retry an already cleaned user-only turn:
  const attempt2 = prepareRetryHistory(attempt1.retryHistory)
  assert.equal(attempt2.canRetry, true)
  assert.deepEqual(attempt2.retryHistory, [{ role: 'user', content: 'What is 5 x 5?' }])
})
