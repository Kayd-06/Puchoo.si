import { describe, expect, it, vi, beforeEach } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import TemporaryAccessPanel from '../workspace/TemporaryAccessPanel';
import TopBar from '../layout/TopBar';

const mockUseAuth = vi.fn();
vi.mock('../../context/AuthContext', () => ({
  useAuth: () => mockUseAuth(),
}));

vi.mock('../../context/ThemeContext', () => ({
  useTheme: () => ({ theme: 'dark', toggleTheme: vi.fn() }),
}));

vi.mock('../../api/client', () => ({
  fetchApi: vi.fn().mockResolvedValue({ items: [], unread_count: 0 }),
}));

const mockListTemporaryAccess = vi.fn();
const mockRequestTemporaryAccess = vi.fn();
const mockApproveTemporaryAccess = vi.fn();
const mockRejectTemporaryAccess = vi.fn();
const mockRevokeTemporaryAccess = vi.fn();

vi.mock('../../api/auth', () => ({
  listTemporaryAccess: (...args) => mockListTemporaryAccess(...args),
  requestTemporaryAccess: (...args) => mockRequestTemporaryAccess(...args),
  approveTemporaryAccess: (...args) => mockApproveTemporaryAccess(...args),
  rejectTemporaryAccess: (...args) => mockRejectTemporaryAccess(...args),
  revokeTemporaryAccess: (...args) => mockRevokeTemporaryAccess(...args),
}));

beforeEach(() => {
  vi.clearAllMocks();
});

describe('TemporaryAccessPanel', () => {
  it('lets a viewer submit a temporary editor access request', async () => {
    const user = userEvent.setup();
    mockUseAuth.mockReturnValue({
      user: {
        id: 'viewer-1',
        full_name: 'Vera Viewer',
        email: 'vera@acme.com',
        workspace_type: 'business',
        role: 'viewer',
      },
      refreshUser: vi.fn().mockResolvedValue(null),
    });

    mockListTemporaryAccess
      .mockResolvedValueOnce({
        items: [],
        audit_logs: [],
        eligible_target_role: 'editor',
        can_approve_editor: false,
        can_approve_admin: false,
      })
      .mockResolvedValueOnce({
        items: [
          {
            id: 'grant-1',
            user_id: 'viewer-1',
            member_name: 'Vera Viewer',
            member_email: 'vera@acme.com',
            base_role: 'viewer',
            requested_role: 'editor',
            status: 'pending',
            duration_minutes: 15,
            reason: 'Run monthly sales check',
            requested_at: new Date().toISOString(),
          },
        ],
        audit_logs: [],
        eligible_target_role: 'editor',
        can_approve_editor: false,
        can_approve_admin: false,
      });

    mockRequestTemporaryAccess.mockResolvedValue({ id: 'grant-1', status: 'pending' });

    render(<TemporaryAccessPanel />);

    expect(await screen.findByText(/Request temporary Editor access/i)).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: '15 min' }));
    await user.type(
      screen.getByPlaceholderText(/Why do you need temporary access/i),
      'Run monthly sales check',
    );
    await user.click(screen.getByRole('button', { name: /Request Editor access/i }));

    await waitFor(() => {
      expect(mockRequestTemporaryAccess).toHaveBeenCalledWith({
        requested_role: 'editor',
        duration_minutes: 15,
        reason: 'Run monthly sales check',
      });
    });

    expect(await screen.findByText(/awaiting approval/i)).toBeInTheDocument();
  });

  it('lets a workspace owner approve, reject, and revoke temporary access grants', async () => {
    const user = userEvent.setup();
    const futureExpiry = new Date(Date.now() + 45 * 60_000).toISOString();
    mockUseAuth.mockReturnValue({
      user: {
        id: 'owner-1',
        full_name: 'Acme Owner',
        email: 'owner@acme.com',
        workspace_type: 'business',
        role: 'owner',
      },
      refreshUser: vi.fn().mockResolvedValue(null),
    });

    mockListTemporaryAccess.mockResolvedValue({
      items: [
        {
          id: 'grant-pending',
          user_id: 'viewer-1',
          member_name: 'Vera Viewer',
          member_email: 'vera@acme.com',
          base_role: 'viewer',
          requested_role: 'editor',
          status: 'pending',
          duration_minutes: 60,
          reason: 'Monthly audit',
          requested_at: new Date().toISOString(),
        },
        {
          id: 'grant-active',
          user_id: 'editor-1',
          member_name: 'Eddie Editor',
          member_email: 'eddie@acme.com',
          base_role: 'editor',
          requested_role: 'admin',
          status: 'active',
          duration_minutes: 60,
          reason: 'Connect database',
          requested_at: new Date().toISOString(),
          expires_at: futureExpiry,
        },
      ],
      audit_logs: [],
      eligible_target_role: null,
      can_approve_editor: true,
      can_approve_admin: true,
    });
    mockApproveTemporaryAccess.mockResolvedValue({ id: 'grant-pending', status: 'active' });
    mockRevokeTemporaryAccess.mockResolvedValue({ id: 'grant-active', status: 'revoked' });

    render(<TemporaryAccessPanel />);

    expect(
      await screen.findByRole('heading', { name: 'Pending requests (1)' }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole('heading', { name: 'Active temporary grants (1)' }),
    ).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'Approve' }));
    await waitFor(() => expect(mockApproveTemporaryAccess).toHaveBeenCalledWith('grant-pending'));

    await user.click(screen.getByRole('button', { name: 'Reject' }));
    await waitFor(() => expect(mockRejectTemporaryAccess).toHaveBeenCalledWith('grant-pending'));

    await user.click(screen.getByRole('button', { name: 'Revoke early' }));
    await waitFor(() => expect(mockRevokeTemporaryAccess).toHaveBeenCalledWith('grant-active'));
  });
});

describe('TopBar temporary access badge', () => {
  it('displays a temporary role badge when temporary_access is active', () => {
    const expiresAt = new Date(Date.now() + 40 * 60_000).toISOString();
    mockUseAuth.mockReturnValue({
      user: {
        id: 'viewer-1',
        full_name: 'Vera Viewer',
        email: 'vera@acme.com',
        workspace_type: 'business',
        role: 'editor',
        temporary_access: {
          grant_id: 'grant-1',
          base_role: 'viewer',
          role: 'editor',
          expires_at: expiresAt,
          duration_minutes: 60,
        },
      },
      logout: vi.fn(),
    });

    render(
      <MemoryRouter>
        <TopBar onOpenNavigation={vi.fn()} />
      </MemoryRouter>,
    );

    expect(screen.getByRole('button', { name: /Temporary Editor access/i })).toBeInTheDocument();
  });
});
