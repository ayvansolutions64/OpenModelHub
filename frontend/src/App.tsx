import { useCallback, useEffect, useState } from 'react'
import './App.css'
import { Sidebar } from './components/layout/Sidebar'
import { Statusbar } from './components/layout/Statusbar'
import { Topbar } from './components/layout/Topbar'
import { ChatView } from './components/views/ChatView'
import { DashboardView } from './components/views/DashboardView'
import { ModelLibraryView } from './components/views/ModelLibraryView'
import { SettingsView } from './components/views/SettingsView'
import { UnlockView } from './components/views/UnlockView'
import { WorkspacesView } from './components/views/WorkspacesView'
import { useAuthSession } from './hooks/useAuthSession'
import { fetchRuntimeStatus, isUnauthorizedError } from './services/api'
import type { RuntimeStatus, View } from './types'
import {
  DEFAULT_RUNTIME_CAPABILITIES,
  DEFAULT_RUNTIME_STATUS,
} from './utils/runtime'

function App() {
  const [activeView, setActiveView] = useState<View>('Dashboard')
  const [runtimeStatus, setRuntimeStatus] = useState<RuntimeStatus>(DEFAULT_RUNTIME_STATUS)

  // Chat preferences persisting across view navigation
  const [chatSelectedModel, setChatSelectedModel] = useState('')
  const [chatMessage, setChatMessage] = useState('')
  const [chatTemperature, setChatTemperature] = useState(0.7)
  const [chatMaxTokens, setChatMaxTokens] = useState(512)
  const [chatSystemPrompt, setChatSystemPrompt] = useState('')
  const [showChatSettings, setShowChatSettings] = useState(false)

  const clearSensitiveWorkspaceState = useCallback(() => {
    setRuntimeStatus(DEFAULT_RUNTIME_STATUS)
    setChatSelectedModel('')
    setChatMessage('')
    setChatSystemPrompt('')
  }, [])

  const auth = useAuthSession({
    onSessionCleared: clearSensitiveWorkspaceState,
  })

  const refreshRuntime = useCallback(async () => {
    if (auth.phase !== 'authenticated') {
      return
    }
    try {
      const data = await fetchRuntimeStatus()
      setRuntimeStatus(data)
    } catch (err: unknown) {
      if (isUnauthorizedError(err)) {
        return
      }
      setRuntimeStatus({
        runtime: 'ollama',
        status: 'disconnected',
        model_count: 0,
        message: 'OpenModelHub could not reach the backend.',
        capabilities: DEFAULT_RUNTIME_CAPABILITIES,
      })
    }
  }, [auth.phase])

  useEffect(() => {
    if (auth.phase !== 'authenticated') {
      return
    }

    let cancelled = false

    async function checkRuntime() {
      try {
        const data = await fetchRuntimeStatus()
        if (!cancelled) {
          setRuntimeStatus(data)
        }
      } catch (err: unknown) {
        if (isUnauthorizedError(err)) {
          return
        }
        if (!cancelled) {
          setRuntimeStatus({
            runtime: 'ollama',
            status: 'disconnected',
            model_count: 0,
            message: 'OpenModelHub could not reach the backend.',
            capabilities: DEFAULT_RUNTIME_CAPABILITIES,
          })
        }
      }
    }

    void checkRuntime()

    return () => {
      cancelled = true
    }
  }, [auth.phase, auth.authEpoch])

  if (auth.phase !== 'authenticated') {
    return (
      <UnlockView
        phase={auth.phase}
        authError={auth.authError}
        sessionNotice={auth.sessionNotice}
        serviceUnavailable={auth.serviceUnavailable}
        onUnlock={auth.unlock}
        onRetryStatus={auth.checkAuthStatus}
      />
    )
  }

  return (
    <main key={auth.authEpoch} className="app-shell">
      <Sidebar
        activeView={activeView}
        onNavigate={setActiveView}
        runtimeStatus={runtimeStatus}
      />

      <section className="main-panel">
        <Topbar
          activeView={activeView}
          onOpenSettings={() => setActiveView('Settings')}
        />

        <div className="content-area">
          {activeView === 'Dashboard' && (
            <DashboardView
              runtimeStatus={runtimeStatus}
              onNavigate={setActiveView}
            />
          )}
          {activeView === 'Model Library' && (
            <ModelLibraryView runtimeStatus={runtimeStatus} />
          )}
          {activeView === 'Chat' && (
            <ChatView
              selectedModel={chatSelectedModel}
              setSelectedModel={setChatSelectedModel}
              message={chatMessage}
              setMessage={setChatMessage}
              temperature={chatTemperature}
              setTemperature={setChatTemperature}
              maxTokens={chatMaxTokens}
              setMaxTokens={setChatMaxTokens}
              systemPrompt={chatSystemPrompt}
              setSystemPrompt={setChatSystemPrompt}
              showChatSettings={showChatSettings}
              setShowChatSettings={setShowChatSettings}
              runtimeStatus={runtimeStatus}
            />
          )}
          {activeView === 'Workspaces' && <WorkspacesView />}
          {activeView === 'Settings' && (
            <SettingsView
              runtimeStatus={runtimeStatus}
              onSettingsSaved={refreshRuntime}
              onLogout={auth.logout}
              onRotationComplete={auth.completeRotationLock}
            />
          )}
        </div>

        <Statusbar runtimeStatus={runtimeStatus} />
      </section>
    </main>
  )
}

export default App
