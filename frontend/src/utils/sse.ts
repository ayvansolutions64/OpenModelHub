export type SSECallbacks = {
  onDelta: (text: string) => void
  onDone: (data: { model?: string; done: boolean }) => void
  onError: (error: string) => void
}

/**
 * Robust incremental Server-Sent Events parser over a ReadableStreamDefaultReader.
 * Correctly handles split UTF-8 boundaries, multi-event chunks, and partial frames.
 */
export async function consumeSSEStream(
  reader: ReadableStreamDefaultReader<Uint8Array>,
  callbacks: SSECallbacks,
): Promise<void> {
  const decoder = new TextDecoder('utf-8')
  let buffer = ''
  let terminalReceived = false

  try {
    while (true) {
      const { done, value } = await reader.read()
      if (done) break

      buffer += decoder.decode(value, { stream: true })
      buffer = processSSEBuffer(buffer, callbacks, (isTerminal) => {
        if (isTerminal) terminalReceived = true
      })

      if (terminalReceived) {
        break
      }
    }

    // Flush any remaining characters in decoder
    buffer += decoder.decode()
    if (buffer.trim() && !terminalReceived) {
      processSSEBuffer(buffer + '\n\n', callbacks, (isTerminal) => {
        if (isTerminal) terminalReceived = true
      })
    }

    if (!terminalReceived) {
      callbacks.onDone({ done: true })
    }
  } catch (err: unknown) {
    if (err instanceof Error && err.name === 'AbortError') {
      // Stream aborted by client
      return
    }
    const message = err instanceof Error ? err.message : 'Connection stream failed.'
    callbacks.onError(message)
  } finally {
    try {
      reader.releaseLock()
    } catch {
      // Reader lock already released
    }
  }
}

/**
 * Process complete SSE event blocks separated by double newlines (\n\n or \r\n\r\n).
 * Returns any trailing partial event buffer.
 */
export function processSSEBuffer(
  buffer: string,
  callbacks: SSECallbacks,
  onTerminal?: (isTerminal: boolean) => void,
): string {
  // Normalize \r\n to \n for clean block splitting
  let normalized = buffer.replace(/\r\n/g, '\n')
  let delimiterIndex: number

  while ((delimiterIndex = normalized.indexOf('\n\n')) !== -1) {
    const rawBlock = normalized.slice(0, delimiterIndex)
    normalized = normalized.slice(delimiterIndex + 2)

    if (!rawBlock.trim()) continue

    let eventType = 'message'
    const dataLines: string[] = []

    const lines = rawBlock.split('\n')
    for (const line of lines) {
      if (line.startsWith('event:')) {
        eventType = line.slice(6).trim()
      } else if (line.startsWith('data:')) {
        dataLines.push(line.slice(5).trim())
      }
    }

    if (dataLines.length === 0) continue
    const rawData = dataLines.join('\n')

    try {
      const parsed = JSON.parse(rawData)
      if (eventType === 'delta') {
        const content = parsed.content
        if (typeof content === 'string') {
          callbacks.onDelta(content)
        }
      } else if (eventType === 'done') {
        if (onTerminal) onTerminal(true)
        callbacks.onDone(parsed)
      } else if (eventType === 'error') {
        if (onTerminal) onTerminal(true)
        callbacks.onError(parsed.error || 'Server streaming error.')
      }
    } catch {
      // Ignore unparseable frames
    }
  }

  return normalized
}
