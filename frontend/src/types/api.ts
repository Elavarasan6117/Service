/**
 * API contract types.
 *
 * These mirror the Pydantic schemas on the backend. The backend serves an
 * OpenAPI document at /api/v1/openapi.json; generating these from it is the
 * recommended next step once the contract settles.
 */

export type ServiceStatus =
  | 'PENDING'
  | 'CALCULATING'
  | 'AVAILABLE'
  | 'NOT_AVAILABLE'
  | 'LOCATION_VERIFICATION_REQUIRED'
  | 'ROUTE_CALCULATION_ERROR'
  | 'NO_SERVICE_LOCATION_CONFIGURED'
  | 'PENDING_REVIEW'

export type UserRole = 'ADMIN' | 'SUPERVISOR' | 'OPERATIONS' | 'SALES' | 'VIEW_ONLY'

export interface User {
  id: string
  username: string
  email: string
  fullName: string
  role: UserRole
  isActive: boolean
  permissions: string[]
}

export interface NearestServiceLocation {
  id: string
  serviceCode: string
  name: string
  latitude: number | null
  longitude: number | null
  serviceArea: string | null
  distanceMeters: number
  distanceKm: number
}

export interface RouteInfo {
  distanceMeters: number
  durationSeconds: number | null
  geometry: string | null
  geometryFormat: string | null
}

export interface ServiceabilityResult {
  customerId: string | null
  customerName: string | null
  checkId: string | null
  status: ServiceStatus
  thresholdMeters: number
  /** Always 'ROAD_DISTANCE'. The decision is never made from a straight line. */
  distanceType: string
  routingProvider: string | null
  nearestServiceLocation: NearestServiceLocation | null
  route: RouteInfo | null
  marginMeters: number | null
  candidateCount: number
  cacheHit: boolean
  degraded: boolean
  errorCode: string | null
  message: string | null
  reason: string | null
  retryable: boolean
  calculatedAt: string | null
  durationMs: number | null
}

export interface Customer {
  id: string
  customerCode: string
  customerName: string
  phone: string | null
  address: string
  formattedAddress: string | null
  area: string | null
  city: string
  pincode: string | null
  serviceType: string | null
  latitude: number | null
  longitude: number | null
  coordinateSource: string | null
  serviceStatus: ServiceStatus
  nearestServiceLocationId: string | null
  nearestServiceDistanceMeters: number | null
  createdAt: string
  updatedAt: string
}

export interface CustomerCreateResponse {
  customer: Customer
  serviceability: ServiceabilityResult | null
}

export interface ServiceLocation {
  id: string
  serviceCode: string
  locationName: string
  address: string | null
  area: string | null
  city: string | null
  pincode: string | null
  latitude: number | null
  longitude: number | null
  serviceArea: string | null
  status: 'ACTIVE' | 'INACTIVE' | 'PENDING_VERIFICATION' | 'INVALID'
  coordinateSource: string
}

export interface ServiceLocationCreatePayload {
  serviceCode: string
  locationName: string
  address?: string
  area?: string
  city?: string
  pincode?: string
  latitude?: number
  longitude?: number
  serviceArea?: string
}

export interface ServiceLocationUpdatePayload {
  locationName?: string
  address?: string
  area?: string
  pincode?: string
  latitude?: number
  longitude?: number
  serviceArea?: string
  status?: ServiceLocation['status']
}

export interface Warehouse {
  id: string
  warehouseCode: string
  warehouseName: string
  address: string | null
  city: string | null
  pincode: string | null
  latitude: number
  longitude: number
  status: string
}

export interface WarehouseCreatePayload {
  warehouseCode: string
  warehouseName: string
  address?: string
  city?: string
  pincode?: string
  latitude: number
  longitude: number
}

export interface WarehouseUpdatePayload {
  warehouseName?: string
  address?: string
  city?: string
  pincode?: string
  latitude?: number
  longitude?: number
  status?: Warehouse['status']
}

export interface MapCustomer {
  id: string
  customerCode: string
  customerName: string
  address: string
  latitude: number
  longitude: number
  serviceStatus: ServiceStatus
  nearestServiceLocationId: string | null
  nearestServiceDistanceMeters: number | null
}

export interface MapOperations {
  thresholdMeters: number
  center: { latitude: number; longitude: number }
  zoom: number
  tileUrl: string
  tileAttribution: string
  warehouses: Warehouse[]
  serviceLocations: ServiceLocation[]
  customers: MapCustomer[]
  generatedAt: string
}

export type RouteOriginKind = 'WAREHOUSE' | 'CUSTOMER'

export interface RoutePreviewOrigin {
  id: string
  name: string
  kind: RouteOriginKind
  latitude: number
  longitude: number
  distanceMeters: number | null
  durationSeconds: number | null
  address: string | null
  selectionBasis: 'ROAD_DISTANCE' | 'GEOGRAPHIC_FALLBACK' | string
}

export interface RoutePreview {
  id: string
  origin: RoutePreviewOrigin
  distanceMeters: number
  durationSeconds: number | null
  geometry: string | null
  geometryFormat: string
  provider: string
  availability: 'CALCULATED_UNVERIFIED' | 'ROUTE_GEOMETRY_UNAVAILABLE'
}

export interface RoutePreviewResult {
  destinationLatitude: number
  destinationLongitude: number
  destinationAddress: string | null
  serviceabilityStatus: 'AVAILABLE' | 'NOT_AVAILABLE' | 'NEEDS_VERIFICATION'
  serviceabilityDistanceMeters: number | null
  serviceabilityDurationSeconds: number | null
  serviceabilityThresholdMeters: number
  serviceabilityMessage: string | null
  nearestWarehouse: RoutePreviewOrigin | null
  nearestCustomer: RoutePreviewOrigin | null
  routes: RoutePreview[]
  warehouseRouteStatus: string
  customerRouteStatus: string
  warehouseRouteMessage: string | null
  customerRouteMessage: string | null
  message: string | null
}

export interface DashboardMetrics {
  date: string
  newCustomers: number
  serviceAvailable: number
  serviceNotAvailable: number
  locationVerificationRequired: number
  routeCalculationErrors: number
  pendingReview: number
  averageDistanceMeters: number | null
  medianDistanceMeters: number | null
  thresholdMeters: number
  byArea: { area: string; count: number }[]
  totalChecks: number
  cacheHitRate: number | null
}

export interface ServiceabilityCheck {
  id: string
  customerId: string | null
  customerCode: string | null
  customerName: string | null
  nearestServiceCode: string | null
  calculatedDistanceMeters: number | null
  distanceKm: number | null
  distanceType: string
  routingProvider: string | null
  thresholdMeters: number
  result: string
  candidateCount: number
  cacheHit: boolean
  errorCode: string | null
  createdByLabel: string
  createdAt: string
}

export interface AddressSuggestion {
  description: string
  placeId: string
  mainText: string
  secondaryText: string
}

export interface AppConfigItem {
  key: string
  value: string
  valueType: string
  description: string | null
  requiresAdmin: boolean
  minValue: string | null
  maxValue: string | null
  updatedAt: string
}

export interface ConfigAuditItem {
  id: string
  configKey: string
  oldValue: string | null
  newValue: string
  changedByLabel: string
  reason: string
  createdAt: string
}

export interface Page<T> {
  items: T[]
  meta: { total: number; page: number; pageSize: number; totalPages: number }
}

export interface ApiErrorBody {
  error: {
    code: string
    message: string
    details: { field?: string; issue?: string; message?: string }[]
    requestId: string | null
  }
}

// --- Customer Route Planner ---------------------------------------------

export type RouteEndpointKind = 'CUSTOMER' | 'WAREHOUSE' | 'SERVICE_LOCATION' | 'MAP_POINT' | 'ADDRESS'
export type PlannedRouteStatus = 'ENABLED' | 'DISABLED'

export interface RouteEndpointDraft {
  kind: RouteEndpointKind
  customerId?: string | null
  warehouseId?: string | null
  serviceLocationId?: string | null
  label?: string | null
  latitude?: number | null
  longitude?: number | null
}

export interface RouteWaypointDraft {
  fromRef: string
  toRef: string
  latitude: number
  longitude: number
}

export interface RouteDraft {
  routeName: string
  description: string | null
  routeType: string
  start: RouteEndpointDraft
  end: RouteEndpointDraft
  stops: { customerId?: string | null; serviceLocationId?: string | null }[]
  waypoints: RouteWaypointDraft[]
}

export interface RouteSavePayload extends RouteDraft {
  version?: number
}

export interface PlannedRouteEndpoint {
  kind: RouteEndpointKind
  customerId: string | null
  warehouseId: string | null
  serviceLocationId: string | null
  label: string
  latitude: number
  longitude: number
}

export interface PlannedRouteStop {
  position: number
  customerId: string | null
  serviceLocationId: string | null
  stopKind: 'CUSTOMER' | 'SERVICE_LOCATION'
  customerCode: string | null
  customerName: string
  address: string | null
  latitude: number
  longitude: number
}

export interface PlannedRouteLeg {
  fromRef: string
  toRef: string
  distanceMeters: number
  durationSeconds: number
}

export interface PlannedRoute {
  id: string | null
  routeCode: string | null
  routeName: string
  description: string | null
  routeType: string
  status: PlannedRouteStatus | null
  start: PlannedRouteEndpoint
  end: PlannedRouteEndpoint
  stops: PlannedRouteStop[]
  waypoints: RouteWaypointDraft[]
  legs: PlannedRouteLeg[]
  geometry: string | null
  totalDistanceMeters: number
  totalDistanceKm: number
  totalDurationSeconds: number
  estimatedDurationMinutes: number
  createdByLabel: string | null
  createdAt: string | null
  updatedByLabel: string | null
  updatedAt: string | null
  calculatedAt: string | null
  version: number | null
  warnings: string[]
}

export interface RoutePreview {
  draft: RouteDraft
  route: PlannedRoute
}

export interface PlannedRouteListItem {
  id: string
  routeCode: string
  routeName: string
  startLabel: string
  endLabel: string
  stopCount: number
  totalDistanceMeters: number | null
  totalDurationSeconds: number | null
  status: PlannedRouteStatus
  version: number
  updatedByLabel: string
  updatedAt: string
}

export interface PlannedRouteListPage {
  items: PlannedRouteListItem[]
  total: number
  page: number
  pageSize: number
}

export interface PlannedRouteSummary {
  totalRoutes: number
  enabledRoutes: number
  disabledRoutes: number
  customersAssigned: number
  totalDistanceMeters: number
  totalDistanceKm: number
  recentlyUpdated: PlannedRouteListItem[]
}

export interface ConnectionSuggestion {
  routeId: string
  routeCode: string
  routeName: string
  nearestStopLabel: string
  nearestStopCustomerId: string | null
  roadDistanceToStopMeters: number
  additionalDistanceMeters: number
  additionalDurationSeconds: number
  suggestedInsertPosition: number
  insertAfterLabel: string
  insertBeforeLabel: string
  updatedTotalDistanceMeters: number
  updatedTotalDurationSeconds: number
  stopCountAfterInsert: number
}

export interface ConnectionCheck {
  suggestions: ConnectionSuggestion[]
  evaluatedRoutes: number
  enabledRoutes: number
  skippedRoutes: { routeName: string; reason: string }[]
  message: string | null
  rules: {
    maxStopDistanceMeters: number
    maxAdditionalDistanceMeters: number
    maxStops: number
    maxDurationMinutes: number
  }
}

// --- New customer route preview (preview only; nothing is saved) ---------

export interface ConnectionPreviewSuggestion {
  routeId: string
  routeCode: string
  routeName: string
  nearestStopLabel: string
  roadDistanceToStopMeters: number
  suggestedInsertPosition: number
  insertAfterLabel: string
  insertBeforeLabel: string
  existingDistanceMeters: number
  existingDurationSeconds: number
  proposedDistanceMeters: number
  proposedDurationSeconds: number
  additionalDistanceMeters: number
  additionalDurationSeconds: number
  stopOrder: string[]
  geometry: string | null
  warnings: string[]
}

export interface ConnectionPreview {
  candidate: { latitude: number; longitude: number }
  previews: ConnectionPreviewSuggestion[]
  message: string | null
  evaluatedRoutes: number
  enabledRoutes: number
}

