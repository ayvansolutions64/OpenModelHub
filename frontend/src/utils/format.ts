import type { InstalledModel } from '../types'

export function formatModelSize(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes < 0) return 'Unknown size'
  if (bytes === 0) return '0 B'

  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  const index = Math.min(
    Math.floor(Math.log(bytes) / Math.log(1024)),
    units.length - 1,
  )

  return `${(bytes / 1024 ** index).toFixed(index >= 3 ? 2 : 1)} ${units[index]}`
}

export function getModelMetadataCompleteness(model: InstalledModel): {
  complete: boolean
  missing: string[]
} {
  const fields: Array<[string, unknown]> = [
    ['Model family', model.details?.family],
    ['Parameter size', model.details?.parameter_size],
    ['Quantization', model.details?.quantization_level],
    ['Model format', model.details?.format],
    ['Context length', model.details?.context_length],
  ]
  const missing = fields
    .filter(([, value]) => value === undefined || value === null || value === '')
    .map(([label]) => label)

  return { complete: missing.length === 0, missing }
}
