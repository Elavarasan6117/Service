export interface MapPoint {
  latitude: number
  longitude: number
}

/**
 * Returns the point only when both values are real numbers inside the valid
 * WGS84 range. Missing, non-numeric and out-of-range values return null, and
 * so does exactly 0,0, which is almost always an empty placeholder.
 */
export function validCoordinates(latitude: unknown, longitude: unknown): MapPoint | null {
  if (typeof latitude !== 'number' || typeof longitude !== 'number') return null
  if (!Number.isFinite(latitude) || !Number.isFinite(longitude)) return null
  if (latitude < -90 || latitude > 90 || longitude < -180 || longitude > 180) return null
  if (latitude === 0 && longitude === 0) return null
  return { latitude, longitude }
}
