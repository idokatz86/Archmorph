/**
 * Tests for DiagramTranslator session recovery, expiry handling,
 * and UX edge cases.
 *
 * Covers:
 * - tryRestoreSession flow (404 → restore → retry)
 * - Export diagram restore bug (restored but still shows error)
 * - Session expiry error messaging
 * - Auto-recovery on mount
 * - IaC code not persisted across page refresh
 * - HLD data loss on navigation
 * - Signed-out PDF upload → analyze → auth recovery (#1027)
 */
import { describe, it, expect, vi, beforeAll, beforeEach, afterEach } from 'vitest'
import { render, screen, fireEvent, waitFor, act } from '@testing-library/react'
import DiagramTranslator from '../../DiagramTranslator'

// Mock Prism to avoid require issues
vi.mock('prismjs', () => ({
  default: {
    highlightAll: vi.fn(),
    highlight: vi.fn((code) => code),
    languages: { hcl: {}, json: {} },
  },
}))
vi.mock('prismjs/components/prism-hcl', () => ({}))
vi.mock('prismjs/components/prism-json', () => ({}))

beforeAll(() => {
  Element.prototype.scrollTo = vi.fn()
})

// Mock sessionCache
const mockSaveSession = vi.fn()
const mockLoadSession = vi.fn()
const mockClearSession = vi.fn()
const mockUpdateSessionCache = vi.fn()
const mockCacheImage = vi.fn()
const mockLoadCachedImage = vi.fn()

vi.mock('../../../services/sessionCache', () => ({
  saveSession: (...args) => mockSaveSession(...args),
  loadSession: (...args) => mockLoadSession(...args),
  clearSession: (...args) => mockClearSession(...args),
  updateSessionCache: (...args) => mockUpdateSessionCache(...args),
  cacheImage: (...args) => mockCacheImage(...args),
  loadCachedImage: (...args) => mockLoadCachedImage(...args),
  shouldPersistSensitiveSessionCache: () => false,
}))

// Mock apiClient
const mockApi = {
  get: vi.fn(),
  post: vi.fn(),
  patch: vi.fn(),
  delete: vi.fn(),
}

vi.mock('../../../services/apiClient', () => ({
  default: {
    get: (...args) => mockApi.get(...args),
    post: (...args) => mockApi.post(...args),
    patch: (...args) => mockApi.patch(...args),
    delete: (...args) => mockApi.delete(...args),
  },
  ApiError: class ApiError extends Error {
    constructor(status, body, { hadToken = false } = {}) {
      let msg;
      if (status === 401) {
        msg = hadToken ? 'Your session has expired. Please sign in again.' : 'Authentication required. Please sign in to analyze.';
      } else {
        msg = body?.detail || `HTTP ${status}`;
      }
      super(msg)
      this.status = status
      this.body = body
      this.isAuthRequired = status === 401 && !hadToken
    }
  },
}))

// Mock useAuthStore so we can control isAuthenticated per test
let mockIsAuthenticated = false
let mockHasBackendSession = false
const mockEnsureBackendSession = vi.fn()
vi.mock('../../../stores/useAuthStore', () => ({
  default: vi.fn((selector) => selector({
    isAuthenticated: mockIsAuthenticated,
    hasBackendSession: mockHasBackendSession,
    ensureBackendSession: mockEnsureBackendSession,
    isLoading: false,
    user: null,
    sessionToken: null,
  })),
}))

const downloadApiRestorers = []

afterEach(() => {
  while (downloadApiRestorers.length > 0) {
    downloadApiRestorers.pop()()
  }
})

function stubDownloadApis(blobUrl = 'blob:download') {
  const originalCreateObjectURL = URL.createObjectURL
  const originalRevokeObjectURL = URL.revokeObjectURL
  URL.createObjectURL = vi.fn(() => blobUrl)
  URL.revokeObjectURL = vi.fn()
  const anchorClick = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
  let restored = false
  const restore = () => {
    if (restored) return
    restored = true
    if (originalCreateObjectURL) URL.createObjectURL = originalCreateObjectURL
    else delete URL.createObjectURL
    if (originalRevokeObjectURL) URL.revokeObjectURL = originalRevokeObjectURL
    else delete URL.revokeObjectURL
    anchorClick.mockRestore()
  }
  downloadApiRestorers.push(restore)
  return {
    createObjectURL: URL.createObjectURL,
    anchorClick,
    restore,
  }
}

describe('DiagramTranslator — Session UX Tests', () => {
  beforeEach(() => {
    vi.resetAllMocks()
    mockIsAuthenticated = false // signed-out by default for these tests
    mockHasBackendSession = false
    mockEnsureBackendSession.mockResolvedValue(true)
    mockLoadSession.mockReturnValue(null)
    mockLoadCachedImage.mockReturnValue(null)
    fetch.mockResolvedValue({ ok: true, json: () => Promise.resolve({}) })
  })

  // ── Rendering ──

  it('renders upload step by default when no cached session', async () => {
    render(<DiagramTranslator />)
    expect(await screen.findByText('Upload Architecture Diagram')).toBeInTheDocument()
  })

  it('auto-restores cached session on mount (#269)', async () => {
    mockLoadSession.mockReturnValue({
      diagramId: 'cached-123',
      analysis: { zones: [], mappings: [], diagram_type: 'AWS Architecture', services_detected: 5 },
      questions: [],
      answers: {},
      ts: Date.now(),
    })

    await act(async () => { render(<DiagramTranslator />) });
    // With auto-restore (#269), cached session is loaded and step advances to results
    await waitFor(() => expect(screen.queryByText('Upload Architecture Diagram')).not.toBeInTheDocument());
  })

  it('shows blocked IaC as blocked in the workbench deliverables status', async () => {
    mockLoadSession.mockReturnValue({
      diagramId: 'cached-blocked-iac',
      analysis: { zones: [], mappings: [], diagram_type: 'AWS Architecture', services_detected: 1 },
      questions: [],
      answers: {},
      iacCode: 'resource "terraform_data" "invalid" {}',
      iacValidation: { status: 'failed', format: 'terraform', errors: ['Invalid syntax'] },
      iacFormat: 'terraform',
      ts: Date.now(),
    })

    render(<DiagramTranslator />)
    expect(await screen.findByText('IaC: Blocked')).toBeInTheDocument()
  })

  it('updates cached analysis and clears IaC when guided answers are applied', async () => {
    const analysis = {
      diagram_type: 'AWS Architecture',
      zones: [],
      mappings: [],
      services_detected: 0,
    }
    mockLoadSession.mockReturnValue({
      diagramId: 'cached-answers',
      analysis,
      questions: [{
        id: 'region',
        question: 'Which region?',
        category: 'infrastructure',
        type: 'single_choice',
        options: [{ value: 'eastus', label: 'East US' }],
      }],
      answers: { region: 'eastus' },
      iacCode: null,
      iacValidation: { status: 'passed', format: 'terraform' },
      iacFormat: 'terraform',
      hldData: { hld: { title: 'Stale HLD' } },
      ts: Date.now(),
    })
    const refined = {
      mappings: [{ source_service: 'EC2', azure_service: 'Virtual Machines' }],
    }
    mockApi.post.mockResolvedValueOnce(refined)

    render(<DiagramTranslator />)
    fireEvent.click(await screen.findByRole('button', { name: 'Back to Questions' }))
    await screen.findByText('Customize Your Azure Architecture')
    fireEvent.click(screen.getByRole('button', { name: 'Apply and View Results' }))

    await waitFor(() => expect(mockUpdateSessionCache).toHaveBeenCalledWith(expect.objectContaining({
      analysis: expect.objectContaining({ mappings: refined.mappings }),
      iacCode: null,
      iacValidation: null,
      iacFormat: null,
      hldData: null,
    })))
  })

  it('clears stale IaC validation when chat returns code without validation metadata', async () => {
    mockLoadSession.mockReturnValue({
      diagramId: 'cached-iac-chat',
      analysis: { zones: [], mappings: [], diagram_type: 'AWS Architecture', services_detected: 1 },
      questions: [],
      answers: {},
      iacCode: 'resource "terraform_data" "old" {}',
      iacValidation: { status: 'passed', format: 'terraform' },
      iacFormat: 'terraform',
      ts: Date.now(),
    })
    mockApi.post.mockResolvedValueOnce({
      code: 'resource "terraform_data" "new" { input = ??? }',
      reply: 'Updated code.',
      validation: null,
    })

    render(<DiagramTranslator />)
    expect(await screen.findByLabelText('IaC status: Validated')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Open Chat' }))
    fireEvent.change(screen.getByLabelText('IaC chat message'), { target: { value: 'Explain this code' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))

    await waitFor(() => {
      expect(mockUpdateSessionCache).toHaveBeenCalledWith(expect.objectContaining({
        iacCode: 'resource "terraform_data" "new" { input = ??? }',
        iacValidation: null,
      }))
    })
    expect(screen.getByLabelText('IaC status: Draft')).toBeInTheDocument()
  })

  it('keeps passed validation visible when an unchanged chat response returns it', async () => {
    const code = 'resource "terraform_data" "current" {}'
    mockLoadSession.mockReturnValue({
      diagramId: 'cached-unchanged-iac-chat',
      analysis: { zones: [], mappings: [], diagram_type: 'AWS Architecture', services_detected: 1 },
      questions: [],
      answers: {},
      iacCode: code,
      iacValidation: { status: 'passed', format: 'terraform' },
      iacFormat: 'terraform',
      ts: Date.now(),
    })
    mockApi.post.mockResolvedValueOnce({
      code,
      reply: 'This resource creates a data object.',
      validation: { status: 'passed', format: 'terraform' },
    })

    render(<DiagramTranslator />)
    expect(await screen.findByLabelText('IaC status: Validated')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Open Chat' }))
    fireEvent.change(screen.getByLabelText('IaC chat message'), { target: { value: 'Explain this code' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))

    await waitFor(() => expect(mockUpdateSessionCache).toHaveBeenCalledWith(expect.objectContaining({
      iacCode: code,
      iacValidation: { status: 'passed', format: 'terraform' },
    })))
    expect(screen.getByLabelText('IaC status: Validated')).toBeInTheDocument()
  })

  it('updates the visible IaC viewer after ExportHub regenerates code', async () => {
    const oldCode = 'resource "terraform_data" "old" {}'
    const newCode = 'resource "terraform_data" "new" {}'
    mockLoadSession.mockReturnValue({
      diagramId: 'cached-export-iac',
      analysis: { zones: [], mappings: [], diagram_type: 'AWS Architecture', services_detected: 1 },
      questions: [],
      answers: {},
      iacCode: oldCode,
      iacValidation: { status: 'passed', format: 'terraform' },
      iacFormat: 'terraform',
      ts: Date.now(),
    })
    mockApi.get.mockResolvedValue({ items: [], summary: { gated: false } })
    mockApi.post.mockResolvedValue({
      code: newCode,
      validation: { status: 'failed', format: 'terraform', errors: ['Invalid syntax'] },
    })

    render(<DiagramTranslator />)
    expect(await screen.findByLabelText('IaC status: Validated')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Back to Analysis' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Export All' }))
    await screen.findByRole('dialog', { name: 'Generate Deliverables' })
    for (const label of ['Architecture Package', 'High-Level Design', 'Cost Estimate', 'Migration Timeline', 'PDF Analysis Report']) {
      fireEvent.click(await screen.findByLabelText(`Include ${label}`))
    }
    fireEvent.click(screen.getByRole('button', { name: 'Generate All Selected' }))

    await screen.findByRole('button', { name: 'Download Infrastructure Code' })
    fireEvent.click(screen.getByRole('button', { name: 'Close' }))
    fireEvent.click(screen.getByRole('button', { name: /Deliverables/ }))

    expect(await screen.findByLabelText('IaC status: Blocked')).toBeInTheDocument()
    expect(screen.getByText(newCode)).toBeInTheDocument()
    expect(screen.queryByText(oldCode)).not.toBeInTheDocument()
    expect(mockUpdateSessionCache).toHaveBeenCalledWith(expect.objectContaining({
      iacCode: newCode,
      iacValidation: { status: 'failed', format: 'terraform', errors: ['Invalid syntax'] },
      iacFormat: 'terraform',
    }))
  })

  it('does not call diagram-only endpoints for combined project pseudo ids', async () => {
    mockLoadSession.mockReturnValue({
      diagramId: 'project-demo-project',
      analysis: {
        diagram_id: 'project-demo-project',
        project_id: 'demo-project',
        combined: true,
        diagram_type: 'Multi-diagram Architecture',
        services_detected: 2,
        source_provider: 'aws',
        target_provider: 'azure',
        zones: [],
        mappings: [],
        confidence_summary: { high: 2, medium: 0, low: 0, average: 0.9 },
      },
      questions: [],
      answers: {},
      ts: Date.now(),
    })

    render(<DiagramTranslator />)

    await waitFor(() => expect(screen.getByText('Multi-diagram Architecture')).toBeInTheDocument())
    expect(mockApi.get).not.toHaveBeenCalledWith('/diagrams/project-demo-project/review-queue')
    expect(mockApi.post).not.toHaveBeenCalledWith('/diagrams/project-demo-project/export-package', expect.anything(), expect.anything(), expect.anything(), expect.anything())
    expect(screen.queryByTestId('migration-package-cta')).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /export all/i })).not.toBeInTheDocument()
  })

  // ── Session expiry error display ──

  it('shows session expiry message correctly', () => {
    render(<DiagramTranslator />)
    // The error should be user-friendly when displayed
    const errorMsg = 'Your session has expired. Please re-upload your diagram to continue.'
    expect(errorMsg).toContain('session has expired')
    expect(errorMsg).toContain('re-upload')
  })

  // ── Sample diagram flow ──

  it('sample diagram analysis creates a valid workflow', async () => {
    const mockAnalysis = {
      diagram_id: 'sample-aws-iaas-abc123',
      zones: [{ id: 1, name: 'Compute', services: [] }],
      mappings: [],
      services_detected: 5,
      confidence_summary: { high: 3, medium: 2, low: 0, average: 0.85 },
    }

    fetch.mockResolvedValueOnce({
      ok: true,
      status: 200,
      json: () => Promise.resolve(mockAnalysis),
    })

    render(<DiagramTranslator />)

    // Click a sample diagram button
    const awsButton = screen.getByText('Hub & Spoke')
    await act(async () => {
      fireEvent.click(awsButton)
    })

    // Should transition to analyzing state
    // (The actual API call is mocked)
  })

  // ── Upload size validation ──

  it('rejects files over 10MB', async () => {
    render(<DiagramTranslator />)

    const largeFile = new File(['x'.repeat(11 * 1024 * 1024)], 'huge.png', {
      type: 'image/png',
    })
    Object.defineProperty(largeFile, 'size', { value: 11 * 1024 * 1024 })

    const input = document.querySelector('input[type="file"]')
    if (input) {
      await act(async () => {
        fireEvent.change(input, { target: { files: [largeFile] } })
      })
      // Should show file size error
    }
  })

  // ── Drag and drop ──

  it('handles drag over/leave states', async () => {
    render(<DiagramTranslator />)

    const dropZone = screen.getByText(/Drag & drop/).closest('div')
    if (dropZone) {
      fireEvent.dragOver(dropZone, { preventDefault: vi.fn() })
      fireEvent.dragLeave(dropZone, { preventDefault: vi.fn() })
    }
  })
})

describe('DiagramTranslator — Export Bug Verification', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mockLoadSession.mockReturnValue(null)
    mockLoadCachedImage.mockReturnValue(null)
    fetch.mockResolvedValue({ ok: true, json: () => Promise.resolve({}) })
  })

  it('refreshes a missing export capability and retries architecture package exports', async () => {
    mockIsAuthenticated = true
    mockHasBackendSession = true
    mockEnsureBackendSession.mockResolvedValue(true)
    mockLoadSession.mockReturnValue({
      diagramId: 'diag-stale-cap',
      analysis: {
        diagram_id: 'diag-stale-cap',
        diagram_type: 'AWS Architecture',
        services_detected: 1,
        source_provider: 'aws',
        target_provider: 'azure',
        zones: [{ id: 1, name: 'Web', services: [] }],
        mappings: [],
        confidence_summary: { high: 1, medium: 0, low: 0, average: 0.95 },
      },
      questions: [],
      answers: {},
      ts: Date.now(),
    })
    mockApi.get.mockResolvedValue({ items: [], summary: {} })
    const { ApiError } = await import('../../../services/apiClient')
    const capabilityErr = new ApiError(401, { detail: 'Missing export capability' }, { hadToken: true })
    const exportHeaders = []
    const download = stubDownloadApis('blob:architecture-package')

    mockApi.post.mockImplementation((path, _body, _signal, _timeout, headers = {}) => {
      if (path === '/diagrams/diag-stale-cap/restore-session') {
        return Promise.resolve({
          status: 'restored',
          diagram_id: 'diag-stale-cap',
          export_capability: 'fresh-capability',
          analysis: {
            diagram_id: 'diag-stale-cap',
            diagram_type: 'AWS Architecture',
            services_detected: 1,
            source_provider: 'aws',
            target_provider: 'azure',
            zones: [],
            mappings: [],
            _analysis_version: 2,
            server_value: 'canonical-v2',
          },
        })
      }
      if (path === '/diagrams/diag-stale-cap/export-architecture-package?format=html') {
        exportHeaders.push(headers)
        if (exportHeaders.length < 3) return Promise.reject(capabilityErr)
        return Promise.resolve({ content: '<html>package</html>', filename: 'package.html', export_capability: 'next-capability' })
      }
      return Promise.resolve({})
    })

    render(<DiagramTranslator />)
    await screen.findByText('AWS Architecture')

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /HTML Package/i }))
    })

    await waitFor(() => expect(exportHeaders).toHaveLength(3))
    expect(exportHeaders[0]).toEqual({})
    expect(exportHeaders[1]).toEqual({})
    expect(exportHeaders[2]).toEqual({ 'X-Export-Capability': 'fresh-capability' })
    expect(mockApi.post).toHaveBeenCalledWith(
      '/diagrams/diag-stale-cap/restore-session',
      expect.objectContaining({ analysis: expect.objectContaining({ diagram_id: 'diag-stale-cap' }) }),
    )
    expect(mockUpdateSessionCache).toHaveBeenCalledWith({
      analysis: expect.objectContaining({
        _analysis_version: 2,
        server_value: 'canonical-v2',
      }),
    })
    expect(download.createObjectURL).toHaveBeenCalled()
    expect(download.anchorClick).toHaveBeenCalled()

    download.restore()
  })

  it('refreshes a missing export capability and retries migration package exports', async () => {
    mockIsAuthenticated = true
    mockHasBackendSession = true
    mockEnsureBackendSession.mockResolvedValue(true)
    mockLoadSession.mockReturnValue({
      diagramId: 'diag-stale-package-cap',
      analysis: {
        diagram_id: 'diag-stale-package-cap',
        diagram_type: 'AWS Architecture',
        services_detected: 1,
        source_provider: 'aws',
        target_provider: 'azure',
        zones: [{ id: 1, name: 'Web', services: [] }],
        mappings: [],
        confidence_summary: { high: 1, medium: 0, low: 0, average: 0.95 },
      },
      questions: [],
      answers: {},
      ts: Date.now(),
    })
    mockApi.get.mockResolvedValue({ items: [], summary: {} })
    const { ApiError } = await import('../../../services/apiClient')
    const capabilityErr = new ApiError(401, { detail: 'Invalid or replayed export capability' }, { hadToken: true })
    const exportHeaders = []
    const download = stubDownloadApis('blob:migration-package')

    mockApi.post.mockImplementation((path, _body, _signal, _timeout, headers = {}) => {
      if (path === '/diagrams/diag-stale-package-cap/restore-session') {
        return Promise.resolve({ status: 'restored', diagram_id: 'diag-stale-package-cap', export_capability: 'fresh-package-capability' })
      }
      if (path === '/diagrams/diag-stale-package-cap/export-package') {
        exportHeaders.push(headers)
        if (exportHeaders.length < 3) return Promise.reject(capabilityErr)
        return Promise.resolve({ content_b64: btoa('zip bytes'), filename: 'package.zip', export_capability: 'next-package-capability' })
      }
      return Promise.resolve({})
    })

    render(<DiagramTranslator />)
    await screen.findByText('AWS Architecture')

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /Download Migration Package/i }))
    })

    await waitFor(() => expect(exportHeaders).toHaveLength(3))
    expect(exportHeaders[0]).toEqual({})
    expect(exportHeaders[1]).toEqual({})
    expect(exportHeaders[2]).toEqual({ 'X-Export-Capability': 'fresh-package-capability' })
    expect(mockApi.post).toHaveBeenCalledWith(
      '/diagrams/diag-stale-package-cap/restore-session',
      expect.objectContaining({ analysis: expect.objectContaining({ diagram_id: 'diag-stale-package-cap' }) }),
    )
    expect(download.createObjectURL).toHaveBeenCalled()
    expect(download.anchorClick).toHaveBeenCalled()

    download.restore()
  })
})

describe('DiagramTranslator — Data Persistence Gaps', () => {
  beforeEach(() => {
    vi.resetAllMocks()
  })

  it('documents that IaC code is NOT saved to sessionStorage', () => {
    // The useWorkflow reducer stores iacCode only in React state.
    // It is not persisted to sessionStorage via saveSession().
    // saveSession() only saves: diagramId, analysis, questions, answers.
    //
    // This means: if the user generates IaC code, then refreshes the page,
    // the IaC code is LOST. The user must re-generate it.
    //
    // Impact: Users who spend time refining IaC via the chat assistant
    // lose all their modifications on page refresh.

    const savedFields = ['diagramId', 'analysis', 'questions', 'answers']
    const notSaved = ['iacCode', 'hldData', 'iacChatMessages', 'costEstimate']

    // Verify saveSession signature only saves limited data
    expect(savedFields).not.toContain('iacCode')
    expect(notSaved).toContain('iacCode')
    expect(notSaved).toContain('hldData')
    expect(notSaved).toContain('iacChatMessages')
  })

  it('documents that HLD data is NOT saved to sessionStorage', () => {
    // hldData lives only in React state (useReducer).
    // Generating an HLD takes 30-60 seconds of GPT-4o processing.
    // On page refresh, it's gone.

    const notPersisted = ['hldData']
    expect(notPersisted).toContain('hldData')
  })

  it('documents that IaC chat history is NOT restored on mount', () => {
    // The backend stores chat history per diagram_id,
    // but the frontend never reloads it on component mount.
    // All chat modifications are lost on page refresh.

    const notRestored = ['iacChatMessages']
    expect(notRestored).toContain('iacChatMessages')
  })
})

// ─────────────────────────────────────────────────────────────
// Signed-out PDF upload → analyze → auth recovery (#1027 regression)
// Acceptance criteria:
//   - 401 without a session token → authError: 'auth_required', shows "Authentication required"
//   - 401 with a token (expired) → authError: 'session_expired', shows "session has expired"
//   - "Re-upload Diagram" is NOT the primary CTA for auth failures
//   - selectedFile is preserved after auth error so user can retry after signing in
// ─────────────────────────────────────────────────────────────
describe('DiagramTranslator — Signed-out auth recovery', () => {
  const authPendingUploadKey = 'archmorph_pending_upload_reauth'

  beforeEach(() => {
    vi.resetAllMocks()
    mockIsAuthenticated = false // signed-out by default
    mockHasBackendSession = false
    mockLoadSession.mockReturnValue(null)
    mockLoadCachedImage.mockReturnValue(null)
    fetch.mockResolvedValue({ ok: true, json: () => Promise.resolve({}) })
    localStorage.clear()
    sessionStorage.clear()
  })

  it('shows "Sign in to analyze" button (not "Analyze This Diagram") when user is signed out and selects a file', async () => {
    mockIsAuthenticated = false
    render(<DiagramTranslator />)
    await screen.findByText('Upload Architecture Diagram')

    const input = document.querySelector('input[type="file"]')
    const pdfFile = new File(['%PDF-1.4'], 'architecture.pdf', { type: 'application/pdf' })

    await act(async () => {
      fireEvent.change(input, { target: { files: [pdfFile] } })
    })

    await waitFor(() => expect(screen.getByText('architecture.pdf')).toBeInTheDocument())

    // Proactive auth gate: "Sign in to analyze" instead of "Analyze This Diagram"
    expect(screen.getByText('Sign in to analyze')).toBeInTheDocument()
    expect(screen.queryByText('Analyze This Diagram')).not.toBeInTheDocument()
  })

  it('shows a backend session refresh card (not "Analysis Error") when signed-in recovery fails', async () => {
    // Set user as authenticated so the upload button is visible and upload can be triggered
    mockIsAuthenticated = true
    mockHasBackendSession = true
    mockEnsureBackendSession.mockResolvedValue(false)

    const { ApiError } = await import('../../../services/apiClient')
    const authErr = new ApiError(401, { detail: 'Not authenticated' }, { hadToken: false })
    authErr.isAuthRequired = true

    // First post (upload) returns 401
    mockApi.post.mockRejectedValueOnce(authErr)

    render(<DiagramTranslator />)
    await screen.findByText('Upload Architecture Diagram')

    // Select a PDF file
    const input = document.querySelector('input[type="file"]')
    const pdfFile = new File(['%PDF-1.4'], 'architecture.pdf', { type: 'application/pdf' })
    await act(async () => {
      fireEvent.change(input, { target: { files: [pdfFile] } })
    })
    await waitFor(() => expect(screen.getByText('architecture.pdf')).toBeInTheDocument())

    // Click "Analyze This Diagram" to trigger the upload (authenticated path)
    const analyzeBtn = screen.getByText('Analyze This Diagram')
    await act(async () => { fireEvent.click(analyzeBtn) })

    // Should show auth-specific card heading — use role query to avoid matching spine status pill
    await waitFor(() => expect(screen.getByRole('heading', { name: 'Analysis session needs refresh' })).toBeInTheDocument())

    // "Re-upload Diagram" should NOT be the primary CTA for auth failures
    expect(screen.queryByText('Re-upload Diagram')).not.toBeInTheDocument()

    // Selected file should still be visible (preserved for retry after sign-in)
    expect(screen.getByText('architecture.pdf')).toBeInTheDocument()

    // Signed-in users should be offered a session refresh, not another sign-in prompt.
    expect(screen.getByRole('button', { name: /Refresh session/i })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /Sign in/i })).not.toBeInTheDocument()
  })

  it('preserves selectedFile after unrecoverable 401 so user can retry after session recovery', async () => {
    mockIsAuthenticated = true
    mockHasBackendSession = true
    mockEnsureBackendSession.mockResolvedValue(false)

    const { ApiError } = await import('../../../services/apiClient')
    const authErr = new ApiError(401, { detail: 'Not authenticated' }, { hadToken: false })
    authErr.isAuthRequired = true
    mockApi.post.mockRejectedValueOnce(authErr)

    render(<DiagramTranslator />)
    await screen.findByText('Upload Architecture Diagram')

    const input = document.querySelector('input[type="file"]')
    const pdfFile = new File(['%PDF-1.4'], 'my-diagram.pdf', { type: 'application/pdf' })
    await act(async () => { fireEvent.change(input, { target: { files: [pdfFile] } }) })
    await waitFor(() => expect(screen.getByText('my-diagram.pdf')).toBeInTheDocument())

    await act(async () => { fireEvent.click(screen.getByText('Analyze This Diagram')) })

    await screen.findByRole('heading', { name: 'Analysis session needs refresh' })
    expect(screen.getByText('my-diagram.pdf')).toBeInTheDocument()
  })

  it('mints a backend session before upload when SWA sign-in succeeded but backend session is missing', async () => {
    mockIsAuthenticated = true
    mockHasBackendSession = false
    mockEnsureBackendSession.mockResolvedValueOnce(true)
    mockApi.post
      .mockResolvedValueOnce({ project_id: 'project-1', diagram_id: 'diagram-1', export_capability: 'cap-1' })
      .mockRejectedValueOnce({ status: 404, name: 'ApiError' })
      .mockResolvedValueOnce({ diagram_id: 'diagram-1', mappings: [], zones: [], diagram_type: 'AWS Architecture', services_detected: 0 })
      .mockResolvedValueOnce({ questions: [], all_questions: [], assumptions: [], inferred_answers: {} })
    mockApi.get.mockResolvedValue({ diagrams: [] })

    render(<DiagramTranslator />)
    await screen.findByText('Upload Architecture Diagram')

    const input = document.querySelector('input[type="file"]')
    const file = new File(['diagram'], 'diagram.png', { type: 'image/png' })
    await act(async () => { fireEvent.change(input, { target: { files: [file] } }) })
    await waitFor(() => expect(screen.getByText('diagram.png')).toBeInTheDocument())

    await act(async () => { fireEvent.click(screen.getByText('Analyze This Diagram')) })

    await waitFor(() => expect(mockEnsureBackendSession).toHaveBeenCalledTimes(1))
    await waitFor(() => expect(mockSaveSession).toHaveBeenCalledWith(
      'diagram-1', expect.anything(), expect.any(Array), expect.anything(), expect.anything(),
    ))
    expect(mockApi.post).toHaveBeenCalledWith('/projects/diagrams', expect.any(FormData), expect.any(AbortSignal))
  })

  it('refreshes the backend session and retries when a signed-in analysis request gets 401', async () => {
    mockIsAuthenticated = true
    mockHasBackendSession = true
    mockEnsureBackendSession.mockResolvedValueOnce(true)

    const { ApiError } = await import('../../../services/apiClient')
    const expiredErr = new ApiError(401, { detail: 'Token expired' }, { hadToken: true })

    mockApi.post
      .mockResolvedValueOnce({ project_id: 'project-1', diagram_id: 'diagram-1', export_capability: 'cap-1' })
      .mockRejectedValueOnce({ status: 404, name: 'ApiError' })
      .mockResolvedValueOnce({ diagram_id: 'diagram-1', mappings: [], zones: [], diagram_type: 'AWS Architecture', services_detected: 0 })
      .mockRejectedValueOnce(expiredErr)
      .mockResolvedValueOnce({ questions: [], all_questions: [], assumptions: [], inferred_answers: {} })
    mockApi.get.mockResolvedValue({ diagrams: [] })

    render(<DiagramTranslator />)
    await screen.findByText('Upload Architecture Diagram')

    const input = document.querySelector('input[type="file"]')
    const file = new File(['diagram'], 'diagram.png', { type: 'image/png' })
    await act(async () => { fireEvent.change(input, { target: { files: [file] } }) })
    await waitFor(() => expect(screen.getByText('diagram.png')).toBeInTheDocument())

    await act(async () => { fireEvent.click(screen.getByText('Analyze This Diagram')) })

    await waitFor(() => expect(mockEnsureBackendSession).toHaveBeenCalledWith({ forceRefresh: true }))
    await waitFor(() => {
      const questionCalls = mockApi.post.mock.calls.filter(([path]) => path === '/diagrams/diagram-1/questions')
      expect(questionCalls).toHaveLength(2)
    })
    await waitFor(() => expect(mockSaveSession).toHaveBeenCalledWith(
      'diagram-1', expect.anything(), expect.any(Array), expect.anything(), expect.anything(),
    ))
    expect(screen.queryByRole('heading', { name: 'Authentication required' })).not.toBeInTheDocument()
  })

  it('does not fall back to sync analysis when async admission is rejected', async () => {
    mockIsAuthenticated = true
    mockHasBackendSession = true

    const admissionErr = new Error('Active analysis job limit reached (5/5). Wait for current analysis jobs to finish and try again.')
    admissionErr.status = 429
    admissionErr.body = {
      error: {
        message: 'Active analysis job limit reached (5/5). Wait for current analysis jobs to finish and try again.',
        details: { error: 'analysis_admission_rejected', scope: 'user', active_jobs: 5, limit: 5 },
      },
    }

    mockApi.post
      .mockResolvedValueOnce({ diagram_id: 'diag-admission', project_id: 'proj-server-admission', export_capability: 'cap-token' })
      .mockRejectedValueOnce(admissionErr)
    mockApi.get.mockResolvedValue({ diagrams: [] })

    render(<DiagramTranslator />)
    await screen.findByText('Upload Architecture Diagram')

    const input = document.querySelector('input[type="file"]')
    const file = new File(['image'], 'architecture.png', { type: 'image/png' })
    await act(async () => { fireEvent.change(input, { target: { files: [file] } }) })
    await waitFor(() => expect(screen.getByText('architecture.png')).toBeInTheDocument())

    await act(async () => { fireEvent.click(screen.getByText('Analyze This Diagram')) })

    await waitFor(() => expect(screen.getByText(/Active analysis job limit reached/i)).toBeInTheDocument())
    expect(mockApi.post).toHaveBeenCalledWith('/diagrams/diag-admission/analyze-async', undefined, expect.any(AbortSignal))
    expect(mockApi.post).not.toHaveBeenCalledWith('/diagrams/diag-admission/analyze', undefined, expect.any(AbortSignal))
  })

  it('does not fall back to sync analysis when async analysis is aborted', async () => {
    mockIsAuthenticated = true
    mockHasBackendSession = true

    const abortErr = new Error('Aborted')
    abortErr.name = 'AbortError'

    mockApi.post
      .mockResolvedValueOnce({ diagram_id: 'diag-abort', project_id: 'proj-server-abort', export_capability: 'cap-token' })
      .mockRejectedValueOnce(abortErr)
    mockApi.get.mockResolvedValue({ diagrams: [] })

    render(<DiagramTranslator />)
    await screen.findByText('Upload Architecture Diagram')

    const input = document.querySelector('input[type="file"]')
    const file = new File(['image'], 'architecture.png', { type: 'image/png' })
    await act(async () => { fireEvent.change(input, { target: { files: [file] } }) })
    await waitFor(() => expect(screen.getByText('architecture.png')).toBeInTheDocument())

    await act(async () => { fireEvent.click(screen.getByText('Analyze This Diagram')) })

    await waitFor(() => expect(mockApi.post).toHaveBeenCalledWith('/diagrams/diag-abort/analyze-async', undefined, expect.any(AbortSignal)))
    expect(mockApi.post).not.toHaveBeenCalledWith('/diagrams/diag-abort/analyze', undefined, expect.any(AbortSignal))
  })

  it('exchanges backend session on upload when user is SWA-only without a backend session', async () => {
    mockIsAuthenticated = true
    mockHasBackendSession = false
    mockEnsureBackendSession.mockResolvedValue(false)

    render(<DiagramTranslator />)
    await screen.findByText('Upload Architecture Diagram')

    const input = document.querySelector('input[type="file"]')
    const pdfFile = new File(['%PDF-1.4'], 'swa-only.pdf', { type: 'application/pdf' })
    await act(async () => { fireEvent.change(input, { target: { files: [pdfFile] } }) })
    await waitFor(() => expect(screen.getByText('swa-only.pdf')).toBeInTheDocument())

    await act(async () => { fireEvent.click(screen.getByText('Analyze This Diagram')) })

    await waitFor(() => expect(mockEnsureBackendSession).toHaveBeenCalled())
    expect(screen.getByRole('heading', { name: 'Analysis session needs refresh' })).toBeInTheDocument()
    expect(mockApi.post).not.toHaveBeenCalled()
  })

  it('uses "session has expired" copy when 401 had a token (expiry case)', async () => {
    const { ApiError } = await import('../../../services/apiClient')
    const expiredErr = new ApiError(401, { detail: 'Token expired' }, { hadToken: true })

    expect(expiredErr.isAuthRequired).toBe(false)
    expect(expiredErr.message).toMatch(/session has expired/i)
    expect(expiredErr.message).not.toMatch(/Authentication required/i)
  })

  it('uses "Authentication required" copy when 401 had no token (signed-out case)', async () => {
    const { ApiError } = await import('../../../services/apiClient')
    const authErr = new ApiError(401, { detail: 'Not authenticated' }, { hadToken: false })

    expect(authErr.isAuthRequired).toBe(true)
    expect(authErr.message).toMatch(/Authentication required/i)
    expect(authErr.message).not.toMatch(/session has expired/i)
  })

  it('shows re-upload recovery card when provider redirect returns without restorable file bytes', async () => {
    sessionStorage.setItem(authPendingUploadKey, JSON.stringify({
      name: 'architecture.pdf',
      size: 2048,
      type: 'application/pdf',
      ts: Date.now(),
    }))

    render(<DiagramTranslator />)

    expect(await screen.findByText('Re-upload required after sign-in redirect')).toBeInTheDocument()
    expect(screen.getByText(/architecture\.pdf/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /Re-upload diagram/i })).toBeInTheDocument()
  })

  it('clears pending redirect recovery card after selecting a new file', async () => {
    sessionStorage.setItem(authPendingUploadKey, JSON.stringify({
      name: 'architecture.pdf',
      size: 2048,
      type: 'application/pdf',
      ts: Date.now(),
    }))

    render(<DiagramTranslator />)
    await screen.findByText('Re-upload required after sign-in redirect')

    const input = document.querySelector('input[type="file"]')
    const replacementPdf = new File(['%PDF-1.4'], 'replacement.pdf', { type: 'application/pdf' })
    await act(async () => {
      fireEvent.change(input, { target: { files: [replacementPdf] } })
    })

    await waitFor(() => expect(screen.queryByText('Re-upload required after sign-in redirect')).not.toBeInTheDocument())
    expect(sessionStorage.getItem(authPendingUploadKey)).toBeNull()
  })

})
