import type { NavigationItem, RuntimeStatus, View } from '../../types'
import { formatRuntimeName } from '../../utils/runtime'

const navigation: NavigationItem[] = [
  { label: 'Dashboard', icon: '◫' },
  { label: 'Model Library', icon: '⬡' },
  { label: 'Chat', icon: '◌' },
  { label: 'Workspaces', icon: '▦' },
  { label: 'Settings', icon: '⚙' },
]

type SidebarProps = {
  activeView: View
  onNavigate: (view: View) => void
  runtimeStatus: RuntimeStatus
}

export function Sidebar({ activeView, onNavigate, runtimeStatus }: SidebarProps) {
  return (
    <aside className="sidebar">
      <div className="brand">
        <div className="brand-mark">
          <span />
          <span />
          <span />
        </div>

        <div className="brand-copy">
          <h1>OpenModelHub</h1>
          <span>YOUR LOCAL AI PLATFORM</span>
        </div>
      </div>

      <div className="workspace-label">WORKSPACE</div>

      <nav className="navigation" aria-label="Main navigation">
        {navigation.map((item) => (
          <button
            key={item.label}
            className={`nav-item ${activeView === item.label ? 'active' : ''}`}
            onClick={() => onNavigate(item.label)}
          >
            <span className="nav-icon">{item.icon}</span>
            <span>{item.label}</span>
            {item.label === 'Model Library' && (
              <span className="nav-arrow">›</span>
            )}
          </button>
        ))}
      </nav>

      <div className="sidebar-bottom">
        <div className="runtime-card">
          <div className="runtime-heading">
            <span
              className={`status-dot ${runtimeStatus.status === 'connected' ? '' : 'offline'}`}
            />
            <span>LOCAL RUNTIME</span>
          </div>
          <p>
            {runtimeStatus.status === 'connected'
              ? `${formatRuntimeName(runtimeStatus.runtime)} connected`
              : `${formatRuntimeName(runtimeStatus.runtime)} disconnected`}
          </p>
          <span className="runtime-caption">
            {runtimeStatus.status === 'connected'
              ? `${runtimeStatus.model_count} installed model${runtimeStatus.model_count === 1 ? '' : 's'} detected.`
              : `Start ${formatRuntimeName(runtimeStatus.runtime)} and the OpenModelHub backend to reconnect.`}
          </span>
        </div>

        <div className="profile">
          <div className="profile-avatar">OM</div>
          <div className="profile-copy">
            <strong>Local workspace</strong>
            <span>Personal environment</span>
          </div>
          <span className="profile-menu">···</span>
        </div>
      </div>
    </aside>
  )
}
