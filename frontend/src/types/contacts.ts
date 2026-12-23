// Types for the Customer Directory. These mirror the responses in
// backend/app/crm/router.py, source.py and service.py. The Excel sheet is the
// only source: nothing here is stored by the application.

// One matching customer, as listed by a search. Enough to tell customers apart.
export interface SearchItem {
  line: number
  name: string
  company: string | null
  customerRef: string | null
}

export interface SearchResult {
  found: boolean
  total: number
  items: SearchItem[]
  truncated: boolean
}

export interface ProfileField {
  label: string
  value: string
}

// The complete row of the one customer the user selected.
export interface CustomerProfile {
  name: string
  company: string | null
  customerRef: string | null
  fields: ProfileField[]
  // Latitude and longitude from the sheet row, when both are present and valid.
  coordinates: { latitude: number; longitude: number } | null
}

// What regular users see: whether an Excel sheet is connected.
export interface DirectoryStatus {
  connected: boolean
}

// What the Admin page sees. The spreadsheet link itself is never included.
export interface ConnectionStatus {
  state: 'NOT_CONNECTED' | 'OK'
  connected: boolean
  sourceLabel: string | null
  sheetName: string | null
  columnMapping: Record<string, string>
  connectedAt: string | null
  connectedBy: string | null
}

export interface SheetSummary {
  name: string
  headers: string[]
  rows: number
}

// What a Test Connection reports. Nothing is saved by it.
export interface TestResult {
  sheets: SheetSummary[]
  sheetName: string
  headers: string[]
  mapping: Record<string, string>
  totals: {
    rows: number
    customers: number
    skipped: number
  }
}

// Column choices the Admin can change. The rest are detected on every search.
export const MAPPING_LABELS: Record<string, string> = {
  name: 'Customer name (required)',
  company: 'Company name',
  customer_ref: 'Customer ID',
}
