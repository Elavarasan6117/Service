import { ApiError } from '../api/client'

// A readable message for any failed request.
export function messageOf(error: unknown): string {
  if (error instanceof ApiError) return error.message
  // The browser reports a failed request (no response at all) as a TypeError.
  if (error instanceof TypeError) {
    return 'Could not reach the server. Check your connection, then try again.'
  }
  if (error instanceof Error) return error.message
  return 'Something went wrong. Please try again.'
}

// Timestamps arrive as UTC ("...Z") and are shown in the viewer's own time zone.
export function formatDateTime(iso: string | null | undefined): string {
  if (!iso) return '—'
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return '—'
  return date.toLocaleString(undefined, {
    day: 'numeric',
    month: 'short',
    year: 'numeric',
    hour: 'numeric',
    minute: '2-digit',
  })
}
