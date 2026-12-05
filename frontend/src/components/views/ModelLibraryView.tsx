import { useEffect, useRef, useState, type FormEvent } from 'react'
import {
  deleteModel,
  fetchActiveModelPull,
  fetchModelPullStatus,
  fetchRegistryModels,
  fetchRuntimeStatus,
  isUnauthorizedError,
  startModelPull,
  syncRegistryModels,
} from '../../services/api'
import type { InstalledModel, ModelPullJob, RegistryListResponse, RuntimeStatus } from '../../types'
import { formatModelSize, getModelMetadataCompleteness } from '../../utils/format'
import { DEFAULT_RUNTIME_STATUS, formatRuntimeName } from '../../utils/runtime'

export interface ModelLibraryViewProps {
  runtimeStatus?: RuntimeStatus
}

export function ModelLibraryView({ runtimeStatus }: ModelLibraryViewProps = {}) {
  const [internalStatus, setInternalStatus] = useState<RuntimeStatus | null>(null)
  const [models, setModels] = useState<InstalledModel[]>([])
  const [expandedModel, setExpandedModel] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [modelName, setModelName] = useState('')
  const [pulling, setPulling] = useState(false)
  const [pullJob, setPullJob] = useState<ModelPullJob | null>(null)
  const [pullError, setPullError] = useState('')
  const [deletingModel, setDeletingModel] = useState('')
  const [deleteError, setDeleteError] = useState('')
  const [deleteMessage, setDeleteMessage] = useState('')
  const isMountedRef = useRef(true)

  const effectiveStatus = runtimeStatus ?? internalStatus ?? DEFAULT_RUNTIME_STATUS
  const capabilities = effectiveStatus.capabilities
  const activeRuntime = (effectiveStatus.runtime || 'ollama').toLowerCase()
  const runtimeName = formatRuntimeName(effectiveStatus.runtime)

  async function handleDeleteModel(model: InstalledModel) {
    const confirmed = window.confirm(
      `Remove "${model.name}" from ${runtimeName}? This deletes its local model data.`
    )
    if (!confirmed || deletingModel) return

    setDeletingModel(model.name)
    setDeleteError('')
    setDeleteMessage('')

    try {
      await deleteModel(model.name)
      setDeleteMessage(`Removed ${model.name}.`)
      await loadInstalledModels(false)
    } catch (exception) {
      setDeleteError(
        exception instanceof Error
          ? exception.message
          : 'An unexpected error occurred while removing the model.'
      )
    } finally {
      setDeletingModel('')
    }
  }

  async function loadInstalledModels(syncWithRuntime = false) {
    if (syncWithRuntime) {
      await syncRegistryModels()
    }
    const data: RegistryListResponse = await fetchRegistryModels()

    const installedModels: InstalledModel[] = data.models.flatMap((registeredModel) => {
      const installation = registeredModel.installations.find(
        (item) => item.runtime.toLowerCase() === activeRuntime && item.status === 'installed',
      )

      if (!installation) return []

      const metadata = installation.metadata ?? registeredModel.metadata
      const name = installation.runtime_model_id

      return [{
        name,
        model: name,
        digest: metadata.digest,
        size: metadata.size ?? 0,
        modified_at: metadata.modified_at,
        details: metadata.details,
        capabilities: metadata.capabilities,
      }]
    })

    setModels(installedModels)
  }

  async function pollPullJob(initialJob: ModelPullJob) {
    setPulling(true)
    setPullJob(initialJob)
    setPullError('')

    let job = initialJob
    try {
      while (
        isMountedRef.current &&
        (job.status === 'queued' || job.status === 'downloading')
      ) {
        await new Promise((resolve) => window.setTimeout(resolve, 1500))
        if (!isMountedRef.current) return
        job = await fetchModelPullStatus(job.id)
        if (!isMountedRef.current) return
        setPullJob(job)
      }

      if (!isMountedRef.current) return

      if (job.status === 'completed') {
        setModelName('')
        await loadInstalledModels(false)
      } else if (job.status === 'interrupted') {
        setPullError(
          job.message || 'Model download was interrupted by backend restart.',
        )
      } else if (job.status === 'failed') {
        setPullError(
          job.message || job.error_message || 'The model download failed.',
        )
      } else if (job.status === 'cancelled') {
        setPullError('The model download was cancelled.')
      }
    } catch (pullException) {
      if (!isMountedRef.current) return
      setPullError(
        pullException instanceof Error
          ? pullException.message
          : 'An unexpected error occurred during the download.',
      )
    } finally {
      if (isMountedRef.current) {
        setPulling(false)
      }
    }
  }

  useEffect(() => {
    isMountedRef.current = true

    async function initialize() {
      if (!runtimeStatus) {
        try {
          const status = await fetchRuntimeStatus()
          if (isMountedRef.current) {
            setInternalStatus(status)
          }
        } catch {
          // Keep default fallback status
        }
      }

      try {
        await loadInstalledModels(false)
      } catch (exception) {
        if (!isMountedRef.current) return
        setError(
          exception instanceof Error
            ? exception.message
            : `Could not load models. Check that the OpenModelHub backend and ${runtimeName} are running.`,
        )
      } finally {
        if (isMountedRef.current) setLoading(false)
      }

      if (capabilities.can_pull_models) {
        try {
          const activeData = await fetchActiveModelPull()
          if (isMountedRef.current && activeData.active_job) {
            void pollPullJob(activeData.active_job)
          }
        } catch (activeException) {
          // Active discovery failure on mount does not block view usage
          if (!isUnauthorizedError(activeException)) {
            console.warn('Could not discover active pull jobs:', activeException)
          }
        }
      }
    }

    void initialize()

    return () => {
      isMountedRef.current = false
    }
  }, [activeRuntime, capabilities.can_pull_models]) // eslint-disable-line react-hooks/exhaustive-deps

  async function handlePull(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const requestedModel = modelName.trim()
    if (!requestedModel || pulling) return

    setPulling(true)
    setPullError('')
    setPullJob(null)

    try {
      const job = await startModelPull(requestedModel)
      if (!isMountedRef.current) return
      await pollPullJob(job)
    } catch (pullException) {
      if (!isMountedRef.current) return
      setPullError(
        pullException instanceof Error
          ? pullException.message
          : 'An unexpected error occurred during the download.',
      )
      setPulling(false)
    }
  }

  return (
    <section className="subpage">
      <div className="page-heading">
        <div>
          <span className="section-kicker">MODEL MANAGEMENT</span>
          <h2>Model library</h2>
          <p>Organize the open-source models you want to run locally.</p>
        </div>
      </div>

      <div className="notice-panel">
        <div className="notice-icon">?</div>
        <div className="model-card-content">
          <h3>Download a model</h3>
          {capabilities.can_pull_models ? (
            <>
              <p>
                Enter an {runtimeName} model identifier. Downloads can be several gigabytes,
                so check the model requirements and available disk space first.
              </p>
              <form className="model-download-form" onSubmit={handlePull}>
                <input
                  value={modelName}
                  onInput={(event) => setModelName(event.currentTarget.value)}
                  onChange={(event) => setModelName(event.target.value)}
                  placeholder="For example: qwen2.5:3b"
                  aria-label={`${runtimeName} model identifier`}
                  disabled={pulling}
                  maxLength={200}
                />
                <button
                  className="primary-button"
                  type="submit"
                  disabled={pulling || !modelName.trim()}
                >
                  {pulling ? 'Downloading?' : 'Download model'}
                </button>
              </form>
            </>
          ) : (
            <p className="capability-disabled-notice">
              Model installation is managed externally by {runtimeName}.
            </p>
          )}

          {pullJob && (
            <div className="model-download-status" role="status">
              <div className="model-download-status-heading">
                <strong>{pullJob.model}</strong>
                <span>
                  {pullJob.status === 'completed'
                    ? 'Complete'
                    : pullJob.status === 'queued'
                    ? 'Queued'
                    : capabilities.has_byte_progress
                    ? `${pullJob.progress.toFixed(1)}%`
                    : pullJob.status === 'downloading'
                    ? 'Downloading…'
                    : pullJob.status}
                </span>
              </div>
              <progress
                className="model-download-progress"
                max={100}
                value={capabilities.has_byte_progress ? pullJob.progress : undefined}
                aria-label="Model download progress"
              />
              <p>{pullJob.message}</p>
              {capabilities.has_byte_progress && pullJob.total_bytes ? (
                <p>
                  {formatModelSize(pullJob.completed_bytes)} of{' '}
                  {formatModelSize(pullJob.total_bytes)}
                </p>
              ) : null}
            </div>
          )}

          {pullError && <p className="chat-error" role="alert">{pullError}</p>}
          <span className="feature-tag">{runtimeName.toUpperCase()} RUNTIME</span>
        </div>
      </div>

      <div className="page-heading model-library-heading">
        <div>
          <h2>Installed models</h2>
          <p>Models discovered from your connected {runtimeName} runtime.</p>
        </div>
        <button
          className="secondary-button"
          type="button"
          onClick={() => {
            setLoading(true)
            setError('')
            void loadInstalledModels(true)
              .catch(() => setError(`Could not refresh models from ${runtimeName}.`))
              .finally(() => setLoading(false))
          }}
          disabled={loading}
        >
          Refresh
        </button>
      </div>

      {deleteError && <p className="chat-error" role="alert">{deleteError}</p>}
      {deleteMessage && <p role="status">{deleteMessage}</p>}

      {loading ? (
        <div className="empty-state">
          <h3>Loading installed models?</h3>
          <p>Reading model information from your local runtime.</p>
        </div>
      ) : error ? (
        <div className="empty-state" role="alert">
          <h3>Model library unavailable</h3>
          <p>{error}</p>
        </div>
      ) : models.length === 0 ? (
        <div className="empty-state">
          <div className="empty-symbol">?</div>
          <h3>No installed models found</h3>
          <p>Download a model above to populate your local library.</p>
        </div>
      ) : (
        <div className="model-list">
          {models.map((model) => (
            <article className="notice-panel model-card" key={model.digest ?? model.name}>
              <div className="notice-icon">?</div>
              <div className="model-card-content">
                <div className="model-card-heading">
                  <div>
                    <h3>{model.name}</h3>
                    <p>
                      {model.details?.family ?? 'Open-source model'}
                      {model.details?.parameter_size
                        ? ` ? ${model.details.parameter_size} parameters`
                        : ''}
                    </p>
                  </div>
                  <div className="model-card-actions">
                    <span className="feature-tag">INSTALLED</span>
                    <button
                      className="secondary-button"
                      type="button"
                      aria-expanded={expandedModel === model.name}
                      onClick={() => setExpandedModel(current => current === model.name ? null : model.name)}
                    >
                      {expandedModel === model.name ? 'Hide details' : 'View details'}
                    </button>
                    {capabilities.can_delete_models && (
                      <button
                        className="secondary-button model-remove-button"
                        type="button"
                        onClick={() => void handleDeleteModel(model)}
                        disabled={Boolean(deletingModel)}
                      >
                        {deletingModel === model.name ? 'Removing...' : 'Remove'}
                      </button>
                    )}
                  </div>
                </div>

                <div className="model-metadata">
                  <div>
                    <span>SIZE</span>
                    <strong>{formatModelSize(model.size)}</strong>
                  </div>
                  <div>
                    <span>QUANTIZATION</span>
                    <strong>{model.details?.quantization_level ?? 'Unknown'}</strong>
                  </div>
                  <div>
                    <span>FORMAT</span>
                    <strong>{model.details?.format?.toUpperCase() ?? 'Unknown'}</strong>
                  </div>
                  <div>
                    <span>CONTEXT LENGTH</span>
                    <strong>{model.details?.context_length?.toLocaleString() ?? 'Unknown'}</strong>
                  </div>
                </div>

                {expandedModel === model.name && (
                  <div className="model-details-panel" aria-label={"Additional details for " + model.name}>
                    <h4>Model specifications</h4>
                    {(() => {
                      const metadataStatus = getModelMetadataCompleteness(model)
                      return (
                        <div className={`metadata-completeness ${metadataStatus.complete ? 'is-complete' : 'is-incomplete'}`} role="status">
                          <strong>{metadataStatus.complete ? 'Metadata complete' : 'Metadata incomplete'}</strong>
                          {!metadataStatus.complete && (
                            <p>Missing: {metadataStatus.missing.join(', ')}</p>
                          )}
                        </div>
                      )
                    })()}
                    <div className="model-metadata model-details-grid">
                      <div>
                        <span>MODEL FAMILY</span>
                        <strong>{model.details?.family ?? 'Unknown'}</strong>
                      </div>
                      <div>
                        <span>PARAMETERS</span>
                        <strong>{model.details?.parameter_size ?? 'Unknown'}</strong>
                      </div>
                      <div>
                        <span>EMBEDDING LENGTH</span>
                        <strong>{model.details?.embedding_length?.toLocaleString() ?? 'Unknown'}</strong>
                      </div>
                      <div>
                        <span>LAST MODIFIED</span>
                        <strong>{model.modified_at ? new Date(model.modified_at).toLocaleString() : 'Unknown'}</strong>
                      </div>
                    </div>
                    <p className="model-details-runtime">Runtime: {runtimeName}</p>
                  </div>
                )}

                {model.capabilities && model.capabilities.length > 0 && (
                  <div className="model-capabilities">
                    {model.capabilities.map((capability) => (
                      <span className="feature-tag" key={capability}>{capability}</span>
                    ))}
                  </div>
                )}
              </div>
            </article>
          ))}
        </div>
      )}
    </section>
  )
}
