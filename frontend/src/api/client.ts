/**
 * API client.
 *
 * Two things worth noting:
 *  - Tokens live in memory with only the refresh token in localStorage. An
 *    access token in localStorage is readable by any injected script; keeping
 *    it in a module variable limits the window.
 *  - A 401 triggers exactly one refresh attempt, and concurrent requests share
 *    that single attempt rather than each firing their own.
 */

import type {
  AddressSuggestion,
  ApiErrorBody,
  ConnectionCheck,
  ConnectionPreview,
  PlannedRoute,
  PlannedRouteListPage,
  PlannedRouteSummary,
  RoutePreview,
  RouteSavePayload,
  RouteDraft,
  AppConfigItem,
  ConfigAuditItem,
  Customer,
  CustomerCreateResponse,
  DashboardMetrics,
  MapOperations,
  RoutePreviewResult,
  Page,
  ServiceabilityCheck,
  ServiceabilityResult,
  ServiceLocation,
  ServiceLocationCreatePayload,
  ServiceLocationUpdatePayload,
  User,
  Warehouse,
  WarehouseCreatePayload,
  WarehouseUpdatePayload,
} from '../types/api'
import type {
  ContactImportMode,
  ContactsBasicResult,
  ContactsBatch,
  ContactsCommitResult,
  ContactsPage,
  ContactsPreview,
} from '../types/contacts'

const BASE = import.meta.env.VITE_API_BASE_URL ?? '/api/v1'
const REFRESH_KEY = 'svc.refreshToken'

let accessToken: string | null = null
let refreshInFlight: Promise<boolean> | null = null

export class ApiError extends Error {
  constructor(
    public status: number,
    public code: string,
    message: string,
    public requestId: string | null = null,
    public details: ApiErrorBody['error']['details'] = [],
  ) {
    super(message)
    this.name = 'ApiError'
  }
}

export function getAccessToken(): string | null {
  return accessToken
}

export function setTokens(access: string, refresh: string): void {
  accessToken = access
  try {
    localStorage.setItem(REFRESH_KEY, refresh)
  } catch {
    // Private browsing or blocked storage: the session still works, it just
    // will not survive a page reload.
  }
}

export function clearTokens(): void {
  accessToken = null
  try {
    localStorage.removeItem(REFRESH_KEY)
  } catch {
    /* ignore */
  }
}

export function hasStoredSession(): boolean {
  try {
    return Boolean(localStorage.getItem(REFRESH_KEY))
  } catch {
    return false
  }
}

async function attemptRefresh(): Promise<boolean> {
  const stored = (() => {
    try {
      return localStorage.getItem(REFRESH_KEY)
    } catch {
      return null
    }
  })()
  if (!stored) return false

  try {
    const response = await fetch(`${BASE}/auth/refresh`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ refreshToken: stored }),
    })
    if (!response.ok) {
      clearTokens()
      return false
    }
    const body = await response.json()
    setTokens(body.accessToken, body.refreshToken)
    return true
  } catch {
    return false
  }
}

async function request<T>(
  path: string,
  init: RequestInit = {},
  retryOn401 = true,
): Promise<T> {
  const headers = new Headers(init.headers)
  if (!(init.body instanceof FormData)) {
    headers.set('Content-Type', 'application/json')
  }
  if (accessToken) headers.set('Authorization', `Bearer ${accessToken}`)

  const response = await fetch(`${BASE}${path}`, { ...init, headers })

  if (response.status === 401 && retryOn401) {
    // Share one refresh across concurrent 401s instead of stampeding.
    refreshInFlight ??= attemptRefresh().finally(() => {
      refreshInFlight = null
    })
    if (await refreshInFlight) {
      return request<T>(path, init, false)
    }
  }

  if (response.status === 204) return undefined as T

  const contentType = response.headers.get('content-type') ?? ''
  if (!response.ok) {
    let code = 'HTTP_ERROR'
    let message = `Request failed with status ${response.status}`
    let requestId: string | null = response.headers.get('X-Request-ID')
    let details: ApiErrorBody['error']['details'] = []
    if (contentType.includes('application/json')) {
      try {
        const body = (await response.json()) as ApiErrorBody
        code = body.error?.code ?? code
        message = body.error?.message ?? message
        requestId = body.error?.requestId ?? requestId
        details = body.error?.details ?? []
      } catch {
        /* keep defaults */
      }
    }
    throw new ApiError(response.status, code, message, requestId, details)
  }

  if (!contentType.includes('application/json')) return undefined as T
  return (await response.json()) as T
}

// --- Auth ---------------------------------------------------------------

export const api = {
  async login(username: string, password: string): Promise<User> {
    const body = await request<{ accessToken: string; refreshToken: string }>(
      '/auth/login',
      { method: 'POST', body: JSON.stringify({ username, password }) },
      false,
    )
    setTokens(body.accessToken, body.refreshToken)
    return api.me()
  },

  async restoreSession(): Promise<User | null> {
    if (!hasStoredSession()) return null
    if (!(await attemptRefresh())) return null
    try {
      return await api.me()
    } catch {
      return null
    }
  },

  me: () => request<User>('/auth/me'),

  logout: async () => {
    try {
      await request('/auth/logout', { method: 'POST' })
    } finally {
      clearTokens()
    }
  },

  streamToken: () =>
    request<{ streamToken: string; expiresIn: number }>('/auth/stream-token', {
      method: 'POST',
    }),

  // --- Customers --------------------------------------------------------

  createCustomer: (payload: Record<string, unknown>) =>
    request<CustomerCreateResponse>('/customers', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  deleteCustomer: (id: string) => request<void>(`/customers/${id}`, { method: 'DELETE' }),

  listCustomers: (params: Record<string, string | number | undefined> = {}) =>
    request<Page<Customer>>(`/customers${qs(params)}`),

  getCustomer: (id: string) => request<Customer>(`/customers/${id}`),

  runCheck: (id: string, forceRefresh = false) =>
    request<ServiceabilityResult>(`/customers/${id}/serviceability-check`, {
      method: 'POST',
      body: JSON.stringify({ forceRefresh }),
    }),

  previewServiceability: (payload: {
    latitude?: number
    longitude?: number
    address?: string
    serviceType?: string
  }) =>
    request<ServiceabilityResult>('/serviceability/preview', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  getServiceability: (id: string) =>
    request<ServiceabilityResult>(`/customers/${id}/serviceability`),

  updateCustomerLocation: (
    id: string,
    latitude: number,
    longitude: number,
    reason?: string,
  ) =>
    request<ServiceabilityResult>(`/customers/${id}/location`, {
      method: 'PATCH',
      body: JSON.stringify({ latitude, longitude, reason }),
    }),

  // --- Geocoding (proxied through the backend; server key stays private) --

  autocomplete: (q: string, sessionToken: string) =>
    request<AddressSuggestion[]>(
      `/geocoding/autocomplete${qs({ q, session_token: sessionToken })}`,
    ),

  geocode: (address: string, placeId?: string, sessionToken?: string) =>
    request<{
      latitude: number
      longitude: number
      formattedAddress: string
      confidence: string
      needsVerification: boolean
      details: Record<string, unknown>
    }>('/geocoding/geocode', {
      method: 'POST',
      body: JSON.stringify({ address, placeId, sessionToken }),
    }),

  reverseGeocode: (latitude: number, longitude: number) =>
    request<{ formattedAddress: string }>('/geocoding/reverse', {
      method: 'POST',
      body: JSON.stringify({ latitude, longitude }),
    }),

  // --- Map, dashboard, history -----------------------------------------

  mapOperations: (params: Record<string, string | number | undefined> = {}) =>
    request<MapOperations>(`/map/operations${qs(params)}`),

  previewRoutes: (
    latitude: number,
    longitude: number,
    excludeCustomerId?: string | null,
    searchRadiusKm = 25,
    candidateLimitPerType = 4,
    destinationAddress?: string | null,
    signal?: AbortSignal,
  ) =>
    request<RoutePreviewResult>('/routes/preview', {
      method: 'POST',
      body: JSON.stringify({
        latitude,
        longitude,
        excludeCustomerId,
        searchRadiusKm,
        candidateLimitPerType,
        destinationAddress,
      }),
      signal,
    }),

  dashboardMetrics: () => request<DashboardMetrics>('/dashboard/metrics'),

  listChecks: (params: Record<string, string | number | undefined> = {}) =>
    request<Page<ServiceabilityCheck>>(`/serviceability/checks${qs(params)}`),

  deleteCheck: (id: string) =>
    request<{ message: string }>(`/serviceability/checks/${id}`, {
      method: 'DELETE',
    }),

  listServiceLocations: (params: Record<string, string | number | undefined> = {}) =>
    request<Page<ServiceLocation>>(`/service-locations${qs(params)}`),

  createServiceLocation: (payload: ServiceLocationCreatePayload) =>
    request<ServiceLocation>('/service-locations', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  updateServiceLocation: (id: string, payload: ServiceLocationUpdatePayload) =>
    request<ServiceLocation>(`/service-locations/${id}`, {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),

  deleteServiceLocation: (id: string) =>
    request<ServiceLocation>(`/service-locations/${id}`, { method: 'DELETE' }),

  // --- Warehouses ---------------------------------------------------------

  listWarehouses: () => request<Warehouse[]>('/warehouses'),

  createWarehouse: (payload: WarehouseCreatePayload) =>
    request<Warehouse>('/warehouses', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  updateWarehouse: (id: string, payload: WarehouseUpdatePayload) =>
    request<Warehouse>(`/warehouses/${id}`, {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),

  deleteWarehouse: (id: string) =>
    request<Warehouse>(`/warehouses/${id}`, { method: 'DELETE' }),

  // --- Admin ------------------------------------------------------------

  listConfig: () => request<AppConfigItem[]>('/admin/config'),

  updateConfig: (key: string, value: string, reason: string) =>
    request<AppConfigItem>(`/admin/config/${encodeURIComponent(key)}`, {
      method: 'PUT',
      body: JSON.stringify({ value, reason }),
    }),

  configHistory: (key: string) =>
    request<ConfigAuditItem[]>(`/admin/config/${encodeURIComponent(key)}/history`),

  routingUsage: () =>
    request<{ provider: string; healthy: boolean; cache: Record<string, unknown> }>(
      '/admin/routing/usage',
    ),

  // --- Import -----------------------------------------------------------

  uploadImport: (file: File) => {
    const form = new FormData()
    form.append('file', file)
    return request<Record<string, unknown>>('/imports', {
      method: 'POST',
      body: form,
    })
  },

  commitImport: (batchId: string) =>
    request<{ committed: number; skipped: number; message: string }>(
      `/imports/${batchId}/commit`,
      { method: 'POST' },
    ),

  // --- Customer contacts (Excel import and search) ----------------------

  contactsPreview: (file: File, sheet?: string, mapping?: Record<string, string>) => {
    const form = new FormData()
    form.append('file', file)
    if (sheet) form.append('sheet', sheet)
    if (mapping) form.append('mapping', JSON.stringify(mapping))
    return request<ContactsPreview>('/contacts/imports/preview', { method: 'POST', body: form })
  },

  contactsCommit: (
    file: File,
    mode: ContactImportMode,
    sheet?: string,
    mapping?: Record<string, string>,
  ) => {
    const form = new FormData()
    form.append('file', file)
    form.append('mode', mode)
    if (sheet) form.append('sheet', sheet)
    if (mapping) form.append('mapping', JSON.stringify(mapping))
    return request<ContactsCommitResult>('/contacts/imports', { method: 'POST', body: form })
  },

  contactsLinkPreview: (url: string, sheet?: string, mapping?: Record<string, string>) => {
    const form = new FormData()
    form.append('url', url)
    if (sheet) form.append('sheet', sheet)
    if (mapping) form.append('mapping', JSON.stringify(mapping))
    return request<ContactsPreview>('/contacts/imports/link/preview', { method: 'POST', body: form })
  },

  contactsLinkCommit: (
    url: string,
    mode: ContactImportMode,
    sheet?: string,
    mapping?: Record<string, string>,
  ) => {
    const form = new FormData()
    form.append('url', url)
    form.append('mode', mode)
    if (sheet) form.append('sheet', sheet)
    if (mapping) form.append('mapping', JSON.stringify(mapping))
    return request<ContactsCommitResult>('/contacts/imports/link', { method: 'POST', body: form })
  },

  contactsResync: (batchId: string) =>
    request<ContactsCommitResult>(`/contacts/imports/${encodeURIComponent(batchId)}/resync`, {
      method: 'POST',
    }),

  contactsHistory: () => request<ContactsBatch[]>('/contacts/imports'),

  contactsSearch: (params: { q?: string; page?: number; size?: number }) =>
    request<ContactsPage>(`/contacts${qs(params)}`),

  contactsBasicSearch: (q: string, limit = 8) =>
    request<ContactsBasicResult>(`/contacts/search${qs({ q, limit })}`),

  // --- Customer Route Planner -------------------------------------------

  routePlannerSummary: () =>
    request<PlannedRouteSummary>('/route-planner/routes/summary'),

  listPlannerRoutes: (params: Record<string, string | number | undefined> = {}) =>
    request<PlannedRouteListPage>(`/route-planner/routes${qs(params)}`),

  plannerStatus: () =>
    request<{ roadRoutingConfigured: boolean }>('/route-planner/status'),

  listEnabledPlannerRoutes: () =>
    request<PlannedRoute[]>('/route-planner/routes/enabled'),

  getPlannerRoute: (id: string) =>
    request<PlannedRoute>(`/route-planner/routes/${id}`),

  createPlannerRoute: (payload: RouteSavePayload) =>
    request<PlannedRoute>('/route-planner/routes', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  updatePlannerRoute: (id: string, payload: RouteSavePayload) =>
    request<PlannedRoute>(`/route-planner/routes/${id}`, {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),

  previewPlannerRoute: (payload: RouteDraft) =>
    request<RoutePreview>('/route-planner/routes/preview', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  insertionPreview: (id: string, customerId: string, position: number, version: number) =>
    request<RoutePreview>(`/route-planner/routes/${id}/insertion-preview`, {
      method: 'POST',
      body: JSON.stringify({ customerId, position, version }),
    }),

  setPlannerRouteStatus: (id: string, enabled: boolean, version: number) =>
    request<PlannedRoute>(`/route-planner/routes/${id}/status`, {
      method: 'POST',
      body: JSON.stringify({ enabled, version }),
    }),

  duplicatePlannerRoute: (id: string) =>
    request<PlannedRoute>(`/route-planner/routes/${id}/duplicate`, { method: 'POST' }),

  deletePlannerRoute: (id: string) =>
    request<void>(`/route-planner/routes/${id}`, { method: 'DELETE' }),

  connectionPreview: (payload: { latitude?: number; longitude?: number; customerId?: string }) =>
    request<ConnectionPreview>('/route-planner/connection-preview', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  connectionCheck: (payload: { customerId?: string; latitude?: number; longitude?: number }) =>
    request<ConnectionCheck>('/route-planner/connection-check', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
}

function qs(params: Record<string, string | number | undefined>): string {
  const search = new URLSearchParams()
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== null && value !== '') {
      search.set(key, String(value))
    }
  }
  const text = search.toString()
  return text ? `?${text}` : ''
}

export const apiBase = BASE
