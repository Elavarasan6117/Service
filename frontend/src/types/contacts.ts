// Types for the customer contacts feature. These mirror the backend responses
// in backend/app/crm/service.py and router.py.

export type ContactImportMode = 'ADD_NEW' | 'UPDATE_EXISTING' | 'ADD_AND_UPDATE'

export interface ContactSheetSummary {
  name: string
  headers: string[]
  rows: number
}

export interface ContactPreviewRow {
  line: number
  name: string
  company: string | null
  contactPerson: string | null
  phone: string | null
  email: string | null
  address: string | null
  gst: string | null
  customerRef: string | null
  warnings: string[]
}

export interface ContactRowIssue {
  line: number
  reason: string
}

export interface ContactsPreview {
  sheets: ContactSheetSummary[]
  sheetName: string
  headers: string[]
  mapping: Record<string, string>
  totals: {
    records: number
    valid: number
    newRecords: number
    existingMatches: number
    duplicatesInFile: number
    rejected: number
    withWarnings: number
  }
  sampleValid: ContactPreviewRow[]
  sampleRejected: ContactRowIssue[]
  sampleDuplicates: ContactRowIssue[]
}

export interface ContactsCommitResult {
  batchId: string
  fileName: string
  sheetName: string
  mode: ContactImportMode
  totalRecords: number
  inserted: number
  updated: number
  skippedDuplicates: number
  skippedNew: number
  rejected: number
}

export interface ContactsBatch {
  id: string
  fileName: string
  sheetName: string
  sourceType: string
  mode: ContactImportMode
  status: string
  createdAt: string | null
  createdBy: string
  totalRecords: number
  inserted: number
  updated: number
  skippedDuplicates: number
  skippedNew: number
  rejected: number
  canResync: boolean
}

export interface ContactRecord {
  id: string
  customerRef: string
  name: string
  company: string | null
  contactPerson: string | null
  phone: string | null
  email: string | null
  gst: string | null
  address: string | null
  extra: Record<string, string>
  updatedAt: string | null
}

export interface ContactsPage {
  total: number
  page: number
  size: number
  items: ContactRecord[]
}

// What a viewer receives. Only the fields the server allows are present.
export interface ContactsBasicResult {
  found: boolean
  matches: { name: string; company?: string; customerRef?: string }[]
}

export const CONTACT_IMPORT_MODES: { value: ContactImportMode; label: string; help: string }[] = [
  {
    value: 'ADD_NEW',
    label: 'Add new customers only',
    help: 'Adds customers that are not in the database. Existing customers are left unchanged.',
  },
  {
    value: 'UPDATE_EXISTING',
    label: 'Update existing customers only',
    help: 'Updates customers already in the database. New customers are not added.',
  },
  {
    value: 'ADD_AND_UPDATE',
    label: 'Add new and update existing',
    help: 'Adds new customers and updates matching ones. Blank cells never erase existing data.',
  },
]

export const CONTACT_FIELD_LABELS: Record<string, string> = {
  name: 'Customer name (required)',
  company: 'Company name',
  contact_person: 'Contact person',
  phone: 'Phone number',
  email: 'Email address',
  address: 'Address',
  gst: 'GST number',
  customer_ref: 'Customer ID',
}
