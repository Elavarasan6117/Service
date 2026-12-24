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

const NUMBER_TEXT = /^[+-]?\d+(\.\d+)?$/

/**
 * Reads a sheet value shown as text, such as "13.0214375" or " 80.1756875 ",
 * and returns it as a number. Anything else (blank, "-", words, "13,02") returns null.
 */
export function numberFromText(text: string): number | null {
  const cleaned = text.trim()
  return NUMBER_TEXT.test(cleaned) ? Number(cleaned) : null
}

/**
 * Finds the Latitude and Longitude fields in the customer's sheet columns and
 * returns them as a valid point, or null. Used when the server gives no coordinates.
 */
export function coordinatesFromFields(fields: { label: string; value: string }[]): MapPoint | null {
  const keyOf = (label: string) => label.trim().toLowerCase().replace(/[\s_\-.()/]+/g, ' ').trim()
  let latitudeText: string | null = null
  let longitudeText: string | null = null
  for (const field of fields) {
    const key = keyOf(field.label)
    if (latitudeText === null && (key === 'latitude' || key === 'lat')) latitudeText = field.value
    else if (longitudeText === null && ['longitude', 'lng', 'long', 'lon'].includes(key)) longitudeText = field.value
  }
  if (latitudeText === null || longitudeText === null) return null
  return validCoordinates(numberFromText(latitudeText), numberFromText(longitudeText))
}
