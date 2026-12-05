import { useEffect, useRef, useState, type FormEvent } from 'react'
import { fetchInstalledModels } from '../../services/api'
import type { ChatViewProps, InstalledModel } from '../../types'
import { DEFAULT_RUNTIME_STATUS } from '../../utils/runtime'
import { useConversationSession } from '../../hooks/useConversationSession'
import { useChatStream } from '../../hooks/useChatStream'
import { ChatToolbar } from '../chat/ChatToolbar'
import { ChatSettingsPanel } from '../chat/ChatSettingsPanel'
import { ChatMessageList } from '../chat/ChatMessageList'
import { ChatInputArea } from '../chat/ChatInputArea'

export function ChatView({
  selectedModel,
  setSelectedModel,
  message,
  setMessage,
  temperature,
  setTemperature,
  maxTokens,
  setMaxTokens,
  systemPrompt,
  setSystemPrompt,
  showChatSettings,
  setShowChatSettings,
  messages: initialMessages,
  setMessages: onMessagesChangeCallback,
  onMessagesChange,
  runtimeStatus,
}: ChatViewProps) {
  const [models, setModels] = useState<InstalledModel[]>([])
  const [modelsLoading, setModelsLoading] = useState(true)
  const [modelsError, setModelsError] = useState('')

  const effectiveStatus = runtimeStatus ?? DEFAULT_RUNTIME_STATUS
  const runtime = effectiveStatus.runtime
  const capabilities = effectiveStatus.capabilities
  const supportsChat = capabilities.supports_chat
  const supportsChatStream = capabilities.supports_chat_stream

  // Persistent conversation session hook
  const session = useConversationSession({
    selectedModel,
    initialMessages,
    onMessagesChange: onMessagesChange ?? onMessagesChangeCallback,
    onBeforeLoad: () => {
      streamRef.current?.abortActiveGeneration()
    },
  })

  // Chat generation stream hook
  const stream = useChatStream({
    selectedModel,
    currentConversationId: session.currentConversationId,
    activeConversationIdRef: session.activeConversationIdRef,
    messages: session.messages,
    setMessages: session.setMessages,
    ensureConversation: session.ensureConversation,
    reconcileConversationMetadata: session.reconcileConversationMetadata,
    temperature,
    maxTokens,
    systemPrompt,
  })

  // Ref bridge to allow session.onBeforeLoad to call stream.abortActiveGeneration safely
  const streamRef = useRef(stream)
  useEffect(() => {
    streamRef.current = stream
  })

  // 1. Initial load: Models and Conversations
  useEffect(() => {
    let cancelled = false

    async function initializeWorkspace() {
      try {
        const modelsData = await fetchInstalledModels()
        if (cancelled) return

        setModels(modelsData.models)

        let initialModel = selectedModel
        const hasSelected = modelsData.models.some(
          (m) => (m.name ?? m.model) === initialModel,
        )
        if (!initialModel || !hasSelected) {
          initialModel = modelsData.models[0]?.name ?? modelsData.models[0]?.model ?? ''
          setSelectedModel(initialModel)
        }

        if (!cancelled) {
          await session.initialize(initialModel)
        }
      } catch {
        if (!cancelled) {
          setModelsError('Could not load models or conversation history.')
        }
      } finally {
        if (!cancelled) {
          setModelsLoading(false)
        }
      }
    }

    void initializeWorkspace()

    return () => {
      cancelled = true
    }
  }, []) // eslint-disable-line react-hooks/exhaustive-deps

  // 2. User selects a different model
  function handleModelChange(newModel: string) {
    if (newModel === selectedModel) return

    stream.abortActiveGeneration()
    setSelectedModel(newModel)

    void session.switchToModel(newModel)
  }

  // 3. Unmount cleanup
  useEffect(() => {
    return () => {
      session.activeLoadSequenceRef.current += 1
    }
  }, [session.activeLoadSequenceRef])

  // 4. New Chat action
  async function handleNewChat() {
    if (stream.sending || session.isCreatingConversation || !selectedModel) return

    stream.abortActiveGeneration()

    try {
      await session.createNewConversation(selectedModel, 'New Chat')
      setMessage('')
    } catch {
      // Session error set by hook
    }
  }

  // 5. Select conversation
  function handleSelectConversation(conversationId: string) {
    void session.loadConversation(conversationId)
  }

  // 6. Rename conversation
  async function handleRenameConversation(conversationId: string, newTitle: string) {
    await session.renameConversation(conversationId, newTitle)
  }

  // 7. Delete conversation
  async function handleDeleteConversation(conversationId: string) {
    try {
      await session.deleteConversation(conversationId, stream.sending)
    } catch {
      // Session error set by hook
    }
  }

  // 8. Prompt Submission
  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()

    const submittedMessage = message.trim()
    if (!submittedMessage || !selectedModel || stream.sending || !supportsChat || !supportsChatStream) {
      return
    }

    setMessage('')
    await stream.submitMessage(submittedMessage)
  }

  const displayError = stream.streamError || session.sessionError

  return (
    <section className="subpage chat-page">
      <div className="page-heading">
        <div>
          <span className="section-kicker">INTERACTIVE WORKSPACE</span>
          <h2>Chat</h2>
          <p>Have a conversation with a model running on your computer.</p>
        </div>

        <label className="chat-model-control">
          <span>MODEL</span>
          <select
            value={selectedModel}
            onChange={(event) => handleModelChange(event.target.value)}
            disabled={modelsLoading || models.length === 0 || stream.sending}
            aria-label="Select model"
          >
            {models.length === 0 && <option value="">No models available</option>}
            {models.map((model) => (
              <option key={model.name} value={model.name}>
                {model.name}
              </option>
            ))}
          </select>
        </label>
      </div>

      <ChatToolbar
        modelConversations={session.modelConversations}
        currentConversation={session.currentConversation}
        currentConversationId={session.currentConversationId}
        isCreatingConversation={session.isCreatingConversation}
        messagesLoading={session.messagesLoading}
        sending={stream.sending}
        selectedModel={selectedModel}
        showChatSettings={showChatSettings}
        onNewChat={handleNewChat}
        onSelectConversation={handleSelectConversation}
        onRenameConversation={handleRenameConversation}
        onDeleteConversation={handleDeleteConversation}
        onToggleChatSettings={() => setShowChatSettings((visible) => !visible)}
      />

      {showChatSettings && (
        <ChatSettingsPanel
          temperature={temperature}
          setTemperature={setTemperature}
          maxTokens={maxTokens}
          setMaxTokens={setMaxTokens}
          systemPrompt={systemPrompt}
          setSystemPrompt={setSystemPrompt}
          sending={stream.sending}
        />
      )}

      <div className="chat-panel">
        <ChatMessageList
          modelsLoading={modelsLoading}
          modelsError={modelsError}
          hasModels={models.length > 0}
          messagesLoading={session.messagesLoading}
          messages={session.messages}
          selectedModel={selectedModel}
          sending={stream.sending}
          error={displayError}
          runtime={runtime}
          supportsChat={supportsChat}
          onSelectSuggestion={setMessage}
          onStop={() => void stream.stopGeneration()}
          onRetry={() => void stream.retryLastMessage()}
        />

        <ChatInputArea
          message={message}
          setMessage={setMessage}
          selectedModel={selectedModel}
          modelsLoading={modelsLoading}
          sending={stream.sending}
          runtime={runtime}
          supportsChat={supportsChat}
          supportsChatStream={supportsChatStream}
          onSubmit={handleSubmit}
        />
      </div>
    </section>
  )
}
