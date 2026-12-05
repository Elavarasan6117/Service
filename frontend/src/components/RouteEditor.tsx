import { useEffect, useMemo, useRef, useState } from 'react'

import { ApiError, api } from '../api/client'
import type {
  AddressSuggestion,
  ServiceLocation,
  Customer,
  PlannedRoute,
  PlannedRouteEndpoint,
  RouteDraft,
  RouteEndpointDraft,
  RouteEndpointKind,
  RoutePreview,
  RouteWaypointDraft,
  Warehouse,
} from '../types/api'
import { RoutePlannerMap, type CandidatePoint } from './RoutePlannerMap'

// ----------------------------------------------------------------------
// Editor model
// ----------------------------------------------------------------------

interface EndpointState {
  kind: RouteEndpointKind
  /** For ADDRESS: true when typed by the user, false when chosen from search. */
  manual: boolean
  customerId: string | null
  warehouseId: string | null
  serviceLocationId: string | null
  label: string
  latitude: number | null
  longitude: number | null
}

interface StopState {
  customerId: string | null
  serviceLocationId: string | null
  customerName: string
  customerCode: string | null
  address: string | null
  latitude: number
  longitude: number
}

interface EditorState {
  name: string
  description: string
  routeType: string
  start: EndpointState
  end: EndpointState
  stops: StopState[]
  waypoints: RouteWaypointDraft[]
}

const EMPTY_ENDPOINT: EndpointState = {
  kind: 'CUSTOMER',
  manual: false,
  customerId: null,
  warehouseId: null,
  serviceLocationId: null,
  label: '',
  latitude: null,
  longitude: null,
}

function endpointFromRoute(endpoint: PlannedRouteEndpoint): EndpointState {
  return {
    kind: endpoint.kind,
    manual: endpoint.kind === 'ADDRESS',
    customerId: endpoint.customerId,
    warehouseId: endpoint.warehouseId,
    serviceLocationId: endpoint.serviceLocationId,
    label: endpoint.label,
    latitude: endpoint.latitude,
    longitude: endpoint.longitude,
  }
}

function stateFromRoute(route: PlannedRoute): EditorState {
  return {
    name: route.routeName,
    description: route.description ?? '',
    routeType: route.routeType,
    start: endpointFromRoute(route.start),
    end: endpointFromRoute(route.end),
    stops: route.stops.map((s) => ({
      customerId: s.customerId,
      serviceLocationId: s.serviceLocationId,
      customerName: s.customerName,
      customerCode: s.customerCode,
      address: s.address,
      latitude: s.latitude,
      longitude: s.longitude,
    })),
    waypoints: route.waypoints.map((w) => ({ ...w })),
  }
}

/** A stop's name in waypoint references: plain customer id, or SVC:<service location id>. */
function stopRef(stop: { customerId: string | null; serviceLocationId: string | null }): string {
  return stop.serviceLocationId ? `SVC:${stop.serviceLocationId}` : String(stop.customerId)
}

function endpointDraft(endpoint: EndpointState): RouteEndpointDraft {
  if (endpoint.kind === 'CUSTOMER') return { kind: 'CUSTOMER', customerId: endpoint.customerId }
  if (endpoint.kind === 'WAREHOUSE') return { kind: 'WAREHOUSE', warehouseId: endpoint.warehouseId }
  if (endpoint.kind === 'SERVICE_LOCATION') return { kind: 'SERVICE_LOCATION', serviceLocationId: endpoint.serviceLocationId }
  return {
    kind: endpoint.kind,
    label: endpoint.label,
    latitude: endpoint.latitude,
    longitude: endpoint.longitude,
  }
}

function buildDraft(state: EditorState): RouteDraft {
  return {
    routeName: state.name.trim(),
    description: state.description.trim() || null,
    routeType: state.routeType,
    start: endpointDraft(state.start),
    end: endpointDraft(state.end),
    stops: state.stops.map((s) =>
      s.serviceLocationId ? { serviceLocationId: s.serviceLocationId } : { customerId: s.customerId },
    ),
    waypoints: state.waypoints,
  }
}

/** Refs as the server names them: START, each customer id, END. */
function refsOf(state: EditorState): string[] {
  return ['START', ...state.stops.map(stopRef), 'END']
}

function labelOfRef(state: EditorState, ref: string): string {
  if (ref === 'START') return state.start.label || 'Start'
  if (ref === 'END') return state.end.label || 'End'
  return state.stops.find((s) => stopRef(s) === ref)?.customerName ?? 'Stop'
}

function endpointReady(endpoint: EndpointState): boolean {
  if (endpoint.kind === 'CUSTOMER') return Boolean(endpoint.customerId)
  if (endpoint.kind === 'WAREHOUSE') return Boolean(endpoint.warehouseId)
  if (endpoint.kind === 'SERVICE_LOCATION') return Boolean(endpoint.serviceLocationId)
  return endpoint.latitude !== null && endpoint.longitude !== null && endpoint.label.trim() !== ''
}

function endpointSummary(endpoint: EndpointState): string {
  if (!endpointReady(endpoint)) return 'Not selected'
  return endpoint.label || `${endpoint.latitude?.toFixed(5)}, ${endpoint.longitude?.toFixed(5)}`
}

function formatKm(meters: number): string {
  return `${(meters / 1000).toFixed(2)} km`
}

function formatMinutes(seconds: number): string {
  return `${Math.ceil(seconds / 60)} min`
}

function newSessionToken(): string {
  try {
    return crypto.randomUUID()
  } catch {
    return `${Date.now()}-${Math.random().toString(36).slice(2)}`
  }
}

// ----------------------------------------------------------------------
// Searchable pickers
// ----------------------------------------------------------------------

function useDebounced<T>(value: T, delay = 300): T {
  const [debounced, setDebounced] = useState(value)
  useEffect(() => {
    const timer = window.setTimeout(() => setDebounced(value), delay)
    return () => window.clearTimeout(timer)
  }, [value, delay])
  return debounced
}

export function CustomerSearch({
  placeholder = 'Search customers by name, code or address',
  onSelect,
  excludeIds = [],
  allowDelete = false,
}: {
  placeholder?: string
  onSelect: (customer: Customer) => void
  excludeIds?: string[]
  /** Admins only: shows a Delete button beside each customer. */
  allowDelete?: boolean
}) {
  const [query, setQuery] = useState('')
  const [results, setResults] = useState<Customer[]>([])
  const [total, setTotal] = useState<number | null>(null)
  const [busy, setBusy] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const debounced = useDebounced(query.trim())

  // Customers load as soon as the editor opens, so the list is visible without any click.
  // Typing narrows it on the server.
  useEffect(() => {
    let active = true
    setBusy(true)
    api
      .listCustomers({ q: debounced || undefined, page_size: 100 })
      .then((page) => {
        if (!active) return
        setResults(page.items)
        setTotal(page.meta.total)
        setError(null)
      })
      .catch((exception: Error) => {
        if (!active) return
        setError(`Could not load customers: ${exception.message}`)
      })
      .finally(() => active && setBusy(false))
    return () => {
      active = false
    }
  }, [debounced])

  const removeCustomer = async (customer: Customer) => {
    if (!window.confirm(`Delete customer "${customer.customerName}" (${customer.customerCode})? This cannot be undone.`)) return
    try {
      await api.deleteCustomer(customer.id)
      setResults((current) => current.filter((c) => c.id !== customer.id))
      setTotal((current) => (current === null ? current : current - 1))
      setError(null)
    } catch (exception) {
      setError(`Could not delete ${customer.customerName}: ${(exception as Error).message}`)
    }
  }

  return (
    <div className="route-search">
      <input
        className="input"
        type="search"
        value={query}
        onChange={(event) => setQuery(event.target.value)}
        placeholder={placeholder}
        aria-label={placeholder}
      />
      <div className="subtle">
        {busy
          ? 'Loading customers…'
          : total !== null
            ? `${total} customer${total === 1 ? '' : 's'} in the database${total > results.length ? ` · showing the first ${results.length}, type to narrow` : ''}`
            : ''}
      </div>
      {error && <div className="field__error">{error}</div>}
      {!busy && !error && results.length === 0 && (
        <div className="subtle route-search__empty">
          {debounced
            ? `No customer matches "${debounced}".`
            : 'No customers exist yet. Create customers on the Dashboard first, then they appear here.'}
        </div>
      )}
      {results.length > 0 && (
        <ul className="route-search__results" role="listbox">
          {results.map((customer) => {
            const hasCoordinates = customer.latitude !== null && customer.longitude !== null
            const excluded = excludeIds.includes(customer.id)
            return (
              <li key={customer.id} className="route-search__row">
                <button
                  type="button"
                  className="route-search__option"
                  disabled={!hasCoordinates || excluded}
                  onClick={() => {
                    onSelect(customer)
                    setQuery('')
                  }}
                >
                  <strong>{customer.customerName}</strong>
                  <span className="subtle"> {customer.customerCode}</span>
                  <div className="subtle">
                    {excluded
                      ? 'Already on this route'
                      : hasCoordinates
                        ? customer.formattedAddress || customer.address
                        : 'No map coordinates — cannot be routed'}
                  </div>
                </button>
                {allowDelete && (
                  <button
                    type="button"
                    className="btn btn--danger btn--sm route-search__delete"
                    onClick={() => void removeCustomer(customer)}
                  >
                    Delete
                  </button>
                )}
              </li>
            )
          })}
        </ul>
      )}
    </div>
  )
}

export function AddressSearch({ onSelect }: { onSelect: (label: string, latitude: number, longitude: number) => void }) {
  const [query, setQuery] = useState('')
  const [suggestions, setSuggestions] = useState<AddressSuggestion[]>([])
  const [error, setError] = useState<string | null>(null)
  const sessionToken = useRef(newSessionToken())
  const debounced = useDebounced(query.trim(), 350)

  useEffect(() => {
    if (debounced.length < 3) {
      setSuggestions([])
      return
    }
    let active = true
    api
      .autocomplete(debounced, sessionToken.current)
      .then((items) => active && setSuggestions(items.slice(0, 6)))
      .catch((exception: Error) => active && setError(exception.message))
    return () => {
      active = false
    }
  }, [debounced])

  const choose = async (suggestion: AddressSuggestion) => {
    try {
      const resolved = await api.geocode(suggestion.description, suggestion.placeId, sessionToken.current)
      sessionToken.current = newSessionToken()
      onSelect(resolved.formattedAddress || suggestion.description, resolved.latitude, resolved.longitude)
      setQuery('')
      setSuggestions([])
      setError(null)
    } catch (exception) {
      setError(exception instanceof ApiError ? exception.message : (exception as Error).message)
    }
  }

  return (
    <div className="route-search">
      <input
        className="input"
        type="search"
        value={query}
        onChange={(event) => setQuery(event.target.value)}
        placeholder="Search an address (Google Maps)"
        aria-label="Search an address"
      />
      {error && <div className="field__error">{error}</div>}
      {suggestions.length > 0 && (
        <ul className="route-search__results" role="listbox">
          {suggestions.map((s) => (
            <li key={s.placeId}>
              <button type="button" className="route-search__option" onClick={() => void choose(s)}>
                <strong>{s.mainText}</strong>
                <div className="subtle">{s.secondaryText}</div>
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}

function ManualAddress({ value, onChange }: { value: EndpointState; onChange: (next: EndpointState) => void }) {
  const [text, setText] = useState(value.label)
  const [lat, setLat] = useState(value.latitude === null ? '' : String(value.latitude))
  const [lng, setLng] = useState(value.longitude === null ? '' : String(value.longitude))
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [found, setFound] = useState<string | null>(null)

  const commit = (label: string, latText: string, lngText: string) => {
    const latitude = Number(latText)
    const longitude = Number(lngText)
    const valid =
      latText.trim() !== '' && lngText.trim() !== '' &&
      Number.isFinite(latitude) && Number.isFinite(longitude) &&
      Math.abs(latitude) <= 90 && Math.abs(longitude) <= 180
    onChange({
      kind: 'ADDRESS',
      manual: true,
      customerId: null,
      warehouseId: null,
      serviceLocationId: null,
      label: label.trim(),
      latitude: valid ? latitude : null,
      longitude: valid ? longitude : null,
    })
  }

  const lookup = async () => {
    if (!text.trim()) {
      setError('Type the address first.')
      return
    }
    setBusy(true)
    setError(null)
    setFound(null)
    try {
      const result = await api.geocode(text.trim())
      setLat(String(result.latitude))
      setLng(String(result.longitude))
      setFound(result.formattedAddress)
      commit(text, String(result.latitude), String(result.longitude))
    } catch (exception) {
      setError((exception as Error).message)
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="route-manual">
      <label className="route-manual__field">
        Address
        <textarea
          className="input"
          rows={2}
          value={text}
          placeholder="e.g. 12, Anna Salai, Chennai 600002"
          onChange={(event) => {
            setText(event.target.value)
            commit(event.target.value, lat, lng)
          }}
        />
      </label>
      <div className="route-manual__coords">
        <label className="route-manual__field">
          Latitude
          <input
            className="input"
            inputMode="decimal"
            value={lat}
            placeholder="13.0827"
            onChange={(event) => {
              setLat(event.target.value)
              commit(text, event.target.value, lng)
            }}
          />
        </label>
        <label className="route-manual__field">
          Longitude
          <input
            className="input"
            inputMode="decimal"
            value={lng}
            placeholder="80.2707"
            onChange={(event) => {
              setLng(event.target.value)
              commit(text, lat, event.target.value)
            }}
          />
        </label>
      </div>
      <div className="route-manual__actions">
        <button type="button" className="btn btn--secondary btn--sm" disabled={busy} onClick={() => void lookup()}>
          {busy ? 'Looking up…' : 'Find coordinates from address'}
        </button>
        <span className="subtle">Or type the latitude and longitude yourself.</span>
      </div>
      {found && <div className="subtle">Found: {found}</div>}
      {error && <div className="field__error">{error}</div>}
    </div>
  )
}

function ServiceLocationList({
  locations,
  onSelect,
}: {
  locations: ServiceLocation[]
  onSelect: (location: ServiceLocation) => void
}) {
  const [filter, setFilter] = useState('')
  const term = filter.trim().toLowerCase()
  const shown = term
    ? locations.filter((l) => `${l.locationName} ${l.serviceCode} ${l.address ?? ''}`.toLowerCase().includes(term))
    : locations
  return (
    <div className="route-search">
      <input
        className="input"
        type="search"
        value={filter}
        onChange={(event) => setFilter(event.target.value)}
        placeholder="Filter service locations by name, code or address"
        aria-label="Filter service locations"
      />
      <div className="subtle">
        {locations.length === 0
          ? 'No active service locations with map coordinates were found.'
          : `${locations.length} active service location${locations.length === 1 ? '' : 's'}${term ? ` · ${shown.length} match` : ''}`}
      </div>
      {shown.length > 0 && (
        <ul className="route-search__results" role="listbox">
          {shown.map((location) => (
            <li key={location.id}>
              <button type="button" className="route-search__option" onClick={() => onSelect(location)}>
                <strong>{location.locationName}</strong>
                <span className="subtle"> {location.serviceCode}</span>
                <div className="subtle">{location.address ?? location.area ?? ''}</div>
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}

function EndpointPicker({
  title,
  value,
  onChange,
  warehouses,
  serviceLocations,
  canDeleteCustomers,
  mapPickActive,
  onToggleMapPick,
}: {
  title: string
  value: EndpointState
  onChange: (next: EndpointState) => void
  warehouses: Warehouse[]
  serviceLocations: ServiceLocation[]
  canDeleteCustomers?: boolean
  mapPickActive: boolean
  onToggleMapPick: () => void
}) {
  const selectedType = value.kind === 'ADDRESS' ? (value.manual ? 'MANUAL' : 'ADDRESS') : value.kind
  const chooseType = (choice: string) => {
    if (choice === 'MANUAL') onChange({ ...EMPTY_ENDPOINT, kind: 'ADDRESS', manual: true })
    else if (choice === 'ADDRESS') onChange({ ...EMPTY_ENDPOINT, kind: 'ADDRESS', manual: false })
    else onChange({ ...EMPTY_ENDPOINT, kind: choice as RouteEndpointKind })
  }
  return (
    <fieldset className="route-endpoint">
      <legend>{title}</legend>
      <div className="route-endpoint__row">
        <select
          className="input"
          value={selectedType}
          onChange={(event) => chooseType(event.target.value)}
          aria-label={`${title} type`}
        >
          <option value="CUSTOMER">Existing customer</option>
          <option value="WAREHOUSE">Warehouse</option>
          <option value="SERVICE_LOCATION">Existing service location</option>
          <option value="MAP_POINT">Map point</option>
          <option value="MANUAL">Type address manually</option>
          <option value="ADDRESS">Search address (Google)</option>
        </select>
        <span className="route-endpoint__current">{endpointSummary(value)}</span>
      </div>

      {value.kind === 'CUSTOMER' && (
        <CustomerSearch
          allowDelete={canDeleteCustomers}
          placeholder="Search a customer for this point"
          onSelect={(customer) =>
            onChange({
              kind: 'CUSTOMER',
              manual: false,
              customerId: customer.id,
              warehouseId: null,
              serviceLocationId: null,
              label: customer.customerName,
              latitude: customer.latitude,
              longitude: customer.longitude,
            })
          }
        />
      )}

      {value.kind === 'WAREHOUSE' && (
        <select
          className="input"
          value={value.warehouseId ?? ''}
          onChange={(event) => {
            const warehouse = warehouses.find((w) => w.id === event.target.value)
            if (!warehouse) return
            onChange({
              kind: 'WAREHOUSE',
              manual: false,
              customerId: null,
              warehouseId: warehouse.id,
              serviceLocationId: null,
              label: warehouse.warehouseName,
              latitude: warehouse.latitude,
              longitude: warehouse.longitude,
            })
          }}
          aria-label={`${title} warehouse`}
        >
          <option value="">{warehouses.length ? 'Choose a warehouse…' : 'No warehouses found'}</option>
          {warehouses
            .filter((w) => w.status === 'ACTIVE')
            .map((w) => (
              <option key={w.id} value={w.id}>
                {w.warehouseName}
              </option>
            ))}
        </select>
      )}

      {value.kind === 'SERVICE_LOCATION' && (
        <ServiceLocationList
          locations={serviceLocations}
          onSelect={(location) =>
            onChange({
              kind: 'SERVICE_LOCATION',
              manual: false,
              customerId: null,
              warehouseId: null,
              serviceLocationId: location.id,
              label: location.locationName,
              latitude: location.latitude,
              longitude: location.longitude,
            })
          }
        />
      )}

      {value.kind === 'MAP_POINT' && (
        <button type="button" className={`btn btn--sm ${mapPickActive ? 'btn--danger' : 'btn--secondary'}`} onClick={onToggleMapPick}>
          {mapPickActive ? 'Stop picking on map' : 'Pick on map'}
        </button>
      )}

      {value.kind === 'ADDRESS' && value.manual && <ManualAddress value={value} onChange={onChange} />}
      {value.kind === 'ADDRESS' && !value.manual && (
        <AddressSearch
          onSelect={(label, latitude, longitude) =>
            onChange({ kind: 'ADDRESS', manual: false, customerId: null, warehouseId: null, serviceLocationId: null, label, latitude, longitude })
          }
        />
      )}
    </fieldset>
  )
}

// ----------------------------------------------------------------------
// Editor
// ----------------------------------------------------------------------

export interface InsertionContext {
  customerId: string
  position: number
  preview: RoutePreview
}

interface Props {
  /** Route being edited, or null to create a new one. */
  route: PlannedRoute | null
  /** Admins only: lets them delete customers from the pickers. */
  canDeleteCustomers?: boolean
  /** Pre-filled from an accepted connection suggestion. Nothing is saved until the user saves. */
  insertion?: InsertionContext | null
  /** Enabled routes, drawn as context. The route being edited is excluded here. */
  enabledRoutes: PlannedRoute[]
  candidate?: CandidatePoint | null
  onClose: () => void
  onSaved: (route: PlannedRoute) => void
}

export function RouteEditor({
  route,
  insertion = null,
  enabledRoutes,
  candidate = null,
  canDeleteCustomers = false,
  onClose,
  onSaved,
}: Props) {
  const initialState = useMemo<EditorState>(() => {
    if (insertion) return stateFromRouteDraft(insertion.preview)
    if (route) return stateFromRoute(route)
    return {
      name: '',
      description: '',
      routeType: 'CUSTOMER_ROUTE',
      start: EMPTY_ENDPOINT,
      end: EMPTY_ENDPOINT,
      stops: [],
      waypoints: [],
    }
  }, [route, insertion])

  const [state, setState] = useState<EditorState>(initialState)
  const [warehouses, setWarehouses] = useState<Warehouse[]>([])
  const [clickMode, setClickMode] = useState<'off' | 'waypoint' | 'start' | 'end'>('off')
  const [waypointLeg, setWaypointLeg] = useState(0)
  const [dragIndex, setDragIndex] = useState<number | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [routingReady, setRoutingReady] = useState<boolean | null>(null)
  const [notice, setNotice] = useState<string | null>(insertion ? 'Suggested insertion loaded. Review the route, then save to apply it.' : null)

  // The last calculated preview and the draft it was calculated from. Save is
  // only enabled while these still match, so the saved route always matches
  // what was previewed.
  const initialPreview = insertion?.preview.route ?? route
  const [preview, setPreview] = useState<PlannedRoute | null>(initialPreview)
  const [calculatedKey, setCalculatedKey] = useState<string | null>(
    initialPreview ? JSON.stringify(buildDraft(initialState)) : null,
  )

  useEffect(() => {
    let active = true
    api
      .listWarehouses()
      .then((list) => active && setWarehouses(list))
      .catch((exception: Error) => active && setError(`Could not load warehouses: ${exception.message}`))
    api
      .plannerStatus()
      .then((status) => active && setRoutingReady(status.roadRoutingConfigured))
      .catch(() => active && setRoutingReady(null))
    return () => {
      active = false
    }
  }, [])

  const [serviceLocations, setServiceLocations] = useState<ServiceLocation[]>([])
  useEffect(() => {
    let active = true
    api
      .listServiceLocations({ status: 'ACTIVE', page_size: 1000 })
      .then((page) => {
        if (!active) return
        setServiceLocations(page.items.filter((l) => l.latitude !== null && l.longitude !== null))
      })
      .catch((exception: Error) => active && setError(`Could not load service locations: ${exception.message}`))
    return () => {
      active = false
    }
  }, [])

  const contextPoints = [
    ...warehouses
      .filter((w) => w.status === 'ACTIVE')
      .map((w) => ({ latitude: w.latitude, longitude: w.longitude, label: w.warehouseName, kind: 'warehouse' as const })),
    ...serviceLocations.map((l) => ({
      latitude: l.latitude as number,
      longitude: l.longitude as number,
      label: l.locationName,
      kind: 'service' as const,
    })),
  ]

  const draft = useMemo(() => buildDraft(state), [state])
  const draftKey = JSON.stringify(draft)
  const stale = preview !== null && calculatedKey !== draftKey
  const legs = refsOf(state)
  const legOptions = legs.slice(0, -1).map((from, index) => ({
    index,
    label: `${labelOfRef(state, from)} → ${labelOfRef(state, legs[index + 1])}`,
  }))
  const readyToCalculate =
    state.name.trim().length > 0 && endpointReady(state.start) && endpointReady(state.end)

  const update = (patch: Partial<EditorState>) => {
    setState((current) => ({ ...current, ...patch }))
    setNotice(null)
  }

  const calculate = async () => {
    setBusy(true)
    setError(null)
    try {
      const result = await api.previewPlannerRoute(draft)
      setPreview(result.route)
      // The server may drop waypoints whose leg no longer exists. Adopt its
      // version of the waypoints and record the key for *that* state, so the
      // route is not flagged stale by our own adjustment.
      const calculatedState: EditorState = { ...state, waypoints: result.draft.waypoints }
      setState(calculatedState)
      setCalculatedKey(JSON.stringify(buildDraft(calculatedState)))
      setNotice(result.route.warnings.length ? result.route.warnings.join(' ') : 'Road route calculated.')
    } catch (exception) {
      setError((exception as Error).message)
    } finally {
      setBusy(false)
    }
  }

  const save = async () => {
    setBusy(true)
    setError(null)
    try {
      const payload = { ...draft, version: route?.version ?? undefined }
      const saved = route && route.id
        ? await api.updatePlannerRoute(route.id, payload)
        : await api.createPlannerRoute(payload)
      onSaved(saved)
    } catch (exception) {
      setError((exception as Error).message)
    } finally {
      setBusy(false)
    }
  }

  const moveStop = (from: number, to: number) => {
    if (from === to || to < 0 || to >= state.stops.length) return
    const stops = [...state.stops]
    const [moved] = stops.splice(from, 1)
    stops.splice(to, 0, moved)
    update({ stops })
  }

  const addStop = (customer: Customer) => {
    if (customer.latitude === null || customer.longitude === null) return
    update({
      stops: [
        ...state.stops,
        {
          customerId: customer.id,
          serviceLocationId: null,
          customerName: customer.customerName,
          customerCode: customer.customerCode,
          address: customer.formattedAddress || customer.address,
          latitude: customer.latitude,
          longitude: customer.longitude,
        },
      ],
    })
  }

  const addServiceStop = (location: ServiceLocation) => {
    if (location.latitude === null || location.longitude === null) return
    update({
      stops: [
        ...state.stops,
        {
          customerId: null,
          serviceLocationId: location.id,
          customerName: location.locationName,
          customerCode: location.serviceCode,
          address: location.address,
          latitude: location.latitude,
          longitude: location.longitude,
        },
      ],
    })
  }

  const handleMapClick = (latitude: number, longitude: number) => {
    if (clickMode === 'start' || clickMode === 'end') {
      const point: EndpointState = {
        kind: 'MAP_POINT',
        manual: false,
        customerId: null,
        warehouseId: null,
        serviceLocationId: null,
        label: `Map point ${latitude.toFixed(5)}, ${longitude.toFixed(5)}`,
        latitude,
        longitude,
      }
      update(clickMode === 'start' ? { start: point } : { end: point })
      setClickMode('off')
      return
    }
    if (clickMode === 'waypoint') {
      const leg = legOptions[waypointLeg]
      if (!leg) return
      update({
        waypoints: [
          ...state.waypoints,
          { fromRef: legs[leg.index], toRef: legs[leg.index + 1], latitude, longitude },
        ],
      })
    }
  }

  const togglePick = (target: 'start' | 'end') => setClickMode((mode) => (mode === target ? 'off' : target))

  const draftPoints = [
    ...(endpointReady(state.start) && state.start.latitude !== null && state.start.longitude !== null
      ? [{ latitude: state.start.latitude, longitude: state.start.longitude, label: 'S', kind: 'start' as const }]
      : []),
    ...state.stops.map((s, index) => ({
      latitude: s.latitude,
      longitude: s.longitude,
      label: String(index + 1),
      kind: 'stop' as const,
    })),
    ...(endpointReady(state.end) && state.end.latitude !== null && state.end.longitude !== null
      ? [{ latitude: state.end.latitude, longitude: state.end.longitude, label: 'E', kind: 'end' as const }]
      : []),
  ]

  const previewLegs = preview?.legs ?? []
  const endpointStops = preview?.stops ?? []

  return (
    <div className="route-editor">
      <div className="route-editor__header">
        <h2>{route ? `Edit route ${route.routeCode ?? ''}`.trim() : 'Create new route'}</h2>
        <div className="route-editor__actions">
          <button type="button" className="btn btn--secondary btn--sm" onClick={onClose} disabled={busy}>
            Cancel
          </button>
        </div>
      </div>

      {routingReady === false && (
        <div className="alert alert--warn" role="alert">
          <span aria-hidden="true">⚠</span>
          <div className="alert__body">
            <strong>Road routing is not set up.</strong> Add <code>ORS_API_KEY</code> to the backend
            environment (backend/.env locally, or the Render dashboard), then restart the backend.
            Routes cannot be calculated or saved until then.
          </div>
        </div>
      )}
      {insertion && (
        <div className="alert alert--info" role="status">
          <span aria-hidden="true">ℹ</span>
          <div className="alert__body">
            New customer will be inserted at stop {insertion.position}. Nothing is saved until you press Save Changes.
          </div>
        </div>
      )}
      {error && (
        <div className="alert alert--error" role="alert">
          <span aria-hidden="true">⚠</span>
          <div className="alert__body">{error}</div>
        </div>
      )}
      {notice && !error && (
        <div className="alert alert--ok" role="status">
          <span aria-hidden="true">✓</span>
          <div className="alert__body">{notice}</div>
        </div>
      )}

      <div className="route-editor__grid">
        <div className="route-editor__form">
          <div className="field">
            <label htmlFor="route-name">Route name</label>
            <input
              id="route-name"
              className="input"
              value={state.name}
              maxLength={255}
              onChange={(event) => update({ name: event.target.value })}
            />
          </div>
          <div className="field">
            <label htmlFor="route-description">Description</label>
            <textarea
              id="route-description"
              className="input"
              rows={2}
              maxLength={2000}
              value={state.description}
              onChange={(event) => update({ description: event.target.value })}
            />
          </div>
          <div className="field">
            <label htmlFor="route-type">Route type</label>
            <select
              id="route-type"
              className="input"
              value={state.routeType}
              onChange={(event) => update({ routeType: event.target.value })}
            >
              <option value="CUSTOMER_ROUTE">Customer route</option>
              <option value="SERVICE_VISIT">Service visit</option>
              <option value="CUSTOM">Custom</option>
            </select>
          </div>

          <EndpointPicker
            title="Start point"
            value={state.start}
            onChange={(start) => update({ start })}
            warehouses={warehouses}
            serviceLocations={serviceLocations}
            canDeleteCustomers={canDeleteCustomers}
            mapPickActive={clickMode === 'start'}
            onToggleMapPick={() => togglePick('start')}
          />
          <EndpointPicker
            title="End point"
            value={state.end}
            onChange={(end) => update({ end })}
            warehouses={warehouses}
            serviceLocations={serviceLocations}
            canDeleteCustomers={canDeleteCustomers}
            mapPickActive={clickMode === 'end'}
            onToggleMapPick={() => togglePick('end')}
          />

          <fieldset className="route-stops">
            <legend>Stops ({state.stops.length})</legend>
            <p className="subtle">Drag a row, or use the arrows, to change the visiting order.</p>
            <ol className="route-stops__list">
              {state.stops.map((stop, index) => (
                <li
                  key={stopRef(stop)}
                  className={`route-stops__item${dragIndex === index ? ' route-stops__item--dragging' : ''}`}
                  draggable
                  onDragStart={() => setDragIndex(index)}
                  onDragOver={(event) => event.preventDefault()}
                  onDrop={(event) => {
                    event.preventDefault()
                    if (dragIndex !== null) moveStop(dragIndex, index)
                    setDragIndex(null)
                  }}
                  onDragEnd={() => setDragIndex(null)}
                >
                  <span className="route-stops__badge">{index + 1}</span>
                  <span className="route-stops__name">
                    {stop.customerName}
                    <span className="subtle"> {stop.customerCode ?? ''}</span>
                  </span>
                  <button type="button" className="btn btn--secondary btn--sm" onClick={() => moveStop(index, index - 1)} aria-label={`Move ${stop.customerName} up`}>↑</button>
                  <button type="button" className="btn btn--secondary btn--sm" onClick={() => moveStop(index, index + 1)} aria-label={`Move ${stop.customerName} down`}>↓</button>
                  <button
                    type="button"
                    className="btn btn--danger btn--sm"
                    onClick={() => update({ stops: state.stops.filter((s) => stopRef(s) !== stopRef(stop)) })}
                  >
                    Remove
                  </button>
                </li>
              ))}
            </ol>
            <p className="subtle route-stops__section">Customers</p>
            <CustomerSearch
              placeholder="Add a customer stop"
              excludeIds={state.stops.flatMap((s) => (s.customerId ? [s.customerId] : []))}
              allowDelete={canDeleteCustomers}
              onSelect={addStop}
            />
            <p className="subtle route-stops__section">Existing service locations</p>
            <ServiceLocationList
              locations={serviceLocations.filter(
                (l) => !state.stops.some((s) => s.serviceLocationId === l.id),
              )}
              onSelect={addServiceStop}
            />
          </fieldset>

          <fieldset className="route-waypoints">
            <legend>Road waypoints ({state.waypoints.length})</legend>
            <p className="subtle">Click the map to shape the road between two points. Waypoints are kept while their leg exists.</p>
            {legOptions.length > 0 && (
              <div className="route-endpoint__row">
                <select
                  className="input"
                  value={waypointLeg}
                  onChange={(event) => setWaypointLeg(Number(event.target.value))}
                  aria-label="Leg for the next waypoint"
                >
                  {legOptions.map((leg) => (
                    <option key={leg.index} value={leg.index}>
                      {leg.label}
                    </option>
                  ))}
                </select>
                <button
                  type="button"
                  className={`btn btn--sm ${clickMode === 'waypoint' ? 'btn--danger' : 'btn--secondary'}`}
                  onClick={() => setClickMode((mode) => (mode === 'waypoint' ? 'off' : 'waypoint'))}
                >
                  {clickMode === 'waypoint' ? 'Stop adding waypoints' : 'Add waypoints on map'}
                </button>
              </div>
            )}
            <ul className="route-waypoints__list">
              {state.waypoints.map((wp, index) => (
                <li key={`${wp.fromRef}-${index}`}>
                  <span>
                    {labelOfRef(state, wp.fromRef)} → {labelOfRef(state, wp.toRef)}{' '}
                    <span className="subtle">({wp.latitude.toFixed(5)}, {wp.longitude.toFixed(5)})</span>
                  </span>
                  <button
                    type="button"
                    className="btn btn--secondary btn--sm"
                    onClick={() => update({ waypoints: state.waypoints.filter((_, i) => i !== index) })}
                  >
                    Remove
                  </button>
                </li>
              ))}
            </ul>
          </fieldset>

          <div className="route-editor__calc">
            <button type="button" className="btn btn--secondary" disabled={busy || !readyToCalculate || routingReady === false} onClick={() => void calculate()}>
              {busy ? 'Working…' : 'Calculate road route'}
            </button>
            {stale && (
              <span className="field__error">The route changed since it was calculated. Recalculate before saving.</span>
            )}
          </div>

          <div className="route-editor__save">
            <button
              type="button"
              className="btn"
              disabled={busy || stale || !preview || !readyToCalculate || routingReady === false}
              onClick={() => void save()}
            >
              {route ? 'Save Changes' : 'Save Route'}
            </button>
            <span className="subtle">
              {preview ? 'Saves the calculated route. The server recalculates it again on save.' : 'Calculate the road route to enable saving.'}
            </span>
          </div>
        </div>

        <div className="route-editor__side">
          <div className="metrics">
            <div className="metric">
              <div className="metric__label">Road distance</div>
              <div className="metric__value">{preview ? `${preview.totalDistanceKm.toFixed(2)} km` : '—'}</div>
            </div>
            <div className="metric">
              <div className="metric__label">Estimated time</div>
              <div className="metric__value">{preview ? `${preview.estimatedDurationMinutes} min` : '—'}</div>
            </div>
            <div className="metric">
              <div className="metric__label">Stops</div>
              <div className="metric__value">{state.stops.length}</div>
            </div>
          </div>

          <RoutePlannerMap
            routes={enabledRoutes.filter((r) => r.id !== route?.id)}
            highlightedRouteId={null}
            contextPoints={contextPoints}
            editing={preview}
            draftPoints={preview ? [] : draftPoints}
            waypoints={state.waypoints}
            candidate={candidate}
            clickMode={clickMode}
            onMapClick={handleMapClick}
            height={440}
          />

          {preview && (
            <div className="route-legs">
              <div className="route-legs__title">Legs in visiting order</div>
              <ol>
                {previewLegs.map((leg, index) => (
                  <li key={`${leg.fromRef}-${leg.toRef}-${index}`}>
                    {preview.legs.length > 0 && (
                      <>
                        <span>
                          {index === 0
                            ? preview.start.label
                            : endpointStops[index - 1]?.customerName ?? 'Stop'}
                          {' → '}
                          {index === previewLegs.length - 1
                            ? preview.end.label
                            : endpointStops[index]?.customerName ?? 'Stop'}
                        </span>
                        <span className="subtle">
                          {' '}
                          {formatKm(leg.distanceMeters)} · {formatMinutes(leg.durationSeconds)}
                        </span>
                      </>
                    )}
                  </li>
                ))}
              </ol>
              <div className="subtle">Total {formatKm(preview.totalDistanceMeters)} · {formatMinutes(preview.totalDurationSeconds)}</div>
            </div>
          )}
        </div>
      </div>
    </div>
  )
}

/** Build the editor state from a calculated preview returned by the insertion-preview endpoint. */
function stateFromRouteDraft(preview: RoutePreview): EditorState {
  const route = preview.route
  return {
    name: preview.draft.routeName,
    description: preview.draft.description ?? '',
    routeType: preview.draft.routeType,
    start: endpointFromRoute(route.start),
    end: endpointFromRoute(route.end),
    stops: route.stops.map((s) => ({
      customerId: s.customerId,
      serviceLocationId: s.serviceLocationId,
      customerName: s.customerName,
      customerCode: s.customerCode,
      address: s.address,
      latitude: s.latitude,
      longitude: s.longitude,
    })),
    waypoints: preview.draft.waypoints.map((w) => ({ ...w })),
  }
}
