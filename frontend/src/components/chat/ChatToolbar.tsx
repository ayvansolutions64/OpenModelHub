import { useState, type FormEvent } from 'react'
import type { ConversationSummary } from '../../types'

export interface ChatToolbarProps {
  modelConversations: ConversationSummary[]
  currentConversation: ConversationSummary | undefined
  currentConversationId: string | null
  isCreatingConversation: boolean
  messagesLoading: boolean
  sending: boolean
  selectedModel: string
  showChatSettings: boolean
  onNewChat: () => void | Promise<void>
  onSelectConversation: (conversationId: string) => void | Promise<void>
  onRenameConversation: (conversationId: string, newTitle: string) => void | Promise<void>
  onDeleteConversation: (conversationId: string) => void | Promise<void>
  onToggleChatSettings: () => void
}

export function ChatToolbar({
  modelConversations,
  currentConversation,
  currentConversationId,
  isCreatingConversation,
  messagesLoading,
  sending,
  selectedModel,
  showChatSettings,
  onNewChat,
  onSelectConversation,
  onRenameConversation,
  onDeleteConversation,
  onToggleChatSettings,
}: ChatToolbarProps) {
  const [isEditingTitle, setIsEditingTitle] = useState(false)
  const [editingTitleText, setEditingTitleText] = useState('')

  async function handleRenameSubmit(overrideTitle?: string) {
    const raw = overrideTitle !== undefined ? overrideTitle : editingTitleText
    if (!currentConversationId || !raw.trim()) {
      setIsEditingTitle(false)
      return
    }

    try {
      await onRenameConversation(currentConversationId, raw.trim())
      setIsEditingTitle(false)
    } catch {
      setIsEditingTitle(false)
    }
  }

  function handleStartEditing() {
    if (currentConversation) {
      setEditingTitleText(currentConversation.title)
      setIsEditingTitle(true)
    }
  }

  function handleFormSubmit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault()
    const formEl = e.currentTarget
    const inputEl = formEl.querySelector('input')
    const titleToSave = inputEl ? inputEl.value : editingTitleText
    void handleRenameSubmit(titleToSave)
  }

  return (
    <div className="chat-session-toolbar">
      <div className="chat-session-left">
        <button
          type="button"
          className="secondary-button new-chat-button"
          onClick={() => void onNewChat()}
          disabled={sending || isCreatingConversation || !selectedModel}
          aria-label="New conversation"
        >
          + New Chat
        </button>

        {modelConversations.length > 0 && (
          <div className="chat-session-selector">
            <label htmlFor="chat-session-select" className="visually-hidden">
              Select conversation
            </label>
            <select
              id="chat-session-select"
              value={currentConversationId ?? ''}
              onChange={(e) => {
                const val = e.target.value
                if (val && val !== currentConversationId) {
                  void onSelectConversation(val)
                }
              }}
              disabled={sending || messagesLoading}
              aria-label="Select conversation"
            >
              {!currentConversationId && (
                <option value="">(New unsaved conversation)</option>
              )}
              {modelConversations.map((c) => (
                <option key={c.id} value={c.id}>
                  {c.title || 'Untitled Chat'}
                </option>
              ))}
            </select>
          </div>
        )}

        {currentConversation && (
          <div className="chat-session-actions">
            {isEditingTitle ? (
              <form className="chat-title-form" onSubmit={handleFormSubmit}>
                <input
                  type="text"
                  value={editingTitleText}
                  onChange={(e) => setEditingTitleText(e.target.value)}
                  maxLength={200}
                  autoFocus
                  onBlur={(e) => void handleRenameSubmit(e.target.value)}
                  aria-label="Edit conversation title"
                />
                <button type="submit" className="text-action-button" title="Save title">
                  ✓
                </button>
                <button
                  type="button"
                  className="text-action-button"
                  onClick={() => setIsEditingTitle(false)}
                  title="Cancel rename"
                >
                  ✕
                </button>
              </form>
            ) : (
              <>
                <button
                  type="button"
                  className="secondary-button rename-chat-button"
                  onClick={handleStartEditing}
                  disabled={sending}
                  aria-label="Rename conversation"
                  title="Rename conversation"
                >
                  Rename
                </button>
                <button
                  type="button"
                  className="secondary-button delete-chat-button"
                  onClick={() => {
                    if (currentConversation) {
                      void onDeleteConversation(currentConversation.id)
                    }
                  }}
                  disabled={sending}
                  aria-label="Delete conversation"
                  title="Delete conversation"
                >
                  Delete
                </button>
              </>
            )}
          </div>
        )}
      </div>

      <div className="chat-session-right">
        <button
          type="button"
          className="secondary-button"
          onClick={onToggleChatSettings}
          aria-expanded={showChatSettings}
          aria-controls="chat-settings-panel"
        >
          {showChatSettings ? 'Hide Chat Settings' : 'Chat Settings'}
        </button>
      </div>
    </div>
  )
}
