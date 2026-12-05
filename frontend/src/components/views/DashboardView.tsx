import type { RuntimeStatus, View } from '../../types'
import { formatRuntimeName } from '../../utils/runtime'

type DashboardViewProps = {
  onNavigate: (view: View) => void
  runtimeStatus: RuntimeStatus
}

function OverviewCard({
  icon,
  label,
  value,
  detail,
  accent,
}: {
  icon: string
  label: string
  value: string
  detail: string
  accent: string
}) {
  return (
    <article className="overview-card">
      <div className="metric-top">
        <span className={`metric-icon ${accent}`}>{icon}</span>
        <span className="metric-label">{label}</span>
      </div>
      <div className="metric-value">{value}</div>
      <div className="metric-detail">{detail}</div>
    </article>
  )
}

export function DashboardView({ onNavigate, runtimeStatus }: DashboardViewProps) {
  return (
    <>
      <section className="welcome">
        <div className="eyebrow">
          <span className="eyebrow-line" />
          YOUR AI ENVIRONMENT
        </div>

        <h2>
          One home for
          <br />
          <span>open-source AI.</span>
        </h2>

        <p className="welcome-description">
          Bring your models, tools, and AI workflows together in one
          organized desktop workspace.
        </p>

        <div className="welcome-actions">
          <button
            className="primary-button"
            onClick={() => onNavigate('Model Library')}
          >
            <span>＋</span> Explore model library
          </button>
          <button
            className="secondary-button"
            onClick={() => onNavigate('Chat')}
          >
            Open chat <span>↗</span>
          </button>
        </div>

        <div className="hero-decoration" aria-hidden="true">
          <div className="orbit orbit-one" />
          <div className="orbit orbit-two" />
          <div className="orbit orbit-three" />
          <div className="orbit-core">
            <div className="core-symbol">
              <span />
              <span />
              <span />
            </div>
          </div>
          <div className="orbit-label orbit-label-top">OPEN SOURCE</div>
          <div className="orbit-label orbit-label-bottom">YOUR MACHINE · YOUR MODELS</div>
        </div>
      </section>

      <section className="section-block">
        <div className="section-heading">
          <div>
            <span className="section-kicker">OVERVIEW</span>
            <h3>Your environment</h3>
          </div>
          <span className="section-note">
            {runtimeStatus.status === 'connected'
              ? 'Runtime connected'
              : 'Awaiting runtime connection'}
          </span>
        </div>

        <div className="overview-grid">
          <OverviewCard
            icon="⬡"
            label="Available models"
            value={String(runtimeStatus.model_count)}
            detail={runtimeStatus.status === 'connected' ? 'Installed models detected' : 'Runtime unavailable'}
            accent="violet"
          />
          <OverviewCard
            icon="◉"
            label="Active runtime"
            value={formatRuntimeName(runtimeStatus.runtime)}
            detail={runtimeStatus.status === 'connected' ? 'Connected' : 'Disconnected'}
            accent="blue"
          />
          <OverviewCard
            icon="▦"
            label="Workspaces"
            value="01"
            detail="Current workspace"
            accent="green"
          />
          <OverviewCard
            icon="⌁"
            label="AI sessions"
            value="00"
            detail="No sessions started"
            accent="orange"
          />
        </div>
      </section>

      <section className="section-block quick-access">
        <div className="section-heading">
          <div>
            <span className="section-kicker">GET STARTED</span>
            <h3>Build your AI workspace</h3>
          </div>
        </div>

        <div className="quick-grid">
          <button
            className="quick-card"
            onClick={() => onNavigate('Model Library')}
          >
            <div className="quick-icon purple">⬡</div>
            <div className="quick-copy">
              <strong>Manage your models</strong>
              <span>Import existing models or prepare to download new ones.</span>
            </div>
            <span className="quick-arrow">↗</span>
          </button>

          <button
            className="quick-card"
            onClick={() => onNavigate('Chat')}
          >
            <div className="quick-icon cyan">◌</div>
            <div className="quick-copy">
              <strong>Start a conversation</strong>
              <span>Open the chat workspace for your local AI models.</span>
            </div>
            <span className="quick-arrow">↗</span>
          </button>

          <button
            className="quick-card"
            onClick={() => onNavigate('Settings')}
          >
            <div className="quick-icon amber">⚙</div>
            <div className="quick-copy">
              <strong>Configure your environment</strong>
              <span>Prepare runtime and storage settings.</span>
            </div>
            <span className="quick-arrow">↗</span>
          </button>
        </div>
      </section>
    </>
  )
}
