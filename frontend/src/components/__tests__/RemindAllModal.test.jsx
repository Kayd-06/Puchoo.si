import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import RemindAllModal from '../RemindAllModal';
import { countRemindableRows, detectEmailColumn } from '../../utils/reminders';
import { fetchApi } from '../../api/client';

vi.mock('../../api/client', () => ({ fetchApi: vi.fn() }));

afterEach(() => {
  vi.clearAllMocks();
});

const SAMPLE_COLUMNS = ['name', 'email', 'amount'];
const SAMPLE_ROWS = [
  { name: 'Riya', email: 'riya@school.org', amount: 2000 },
  { name: 'Kabir', email: 'kabir@school.org', amount: 1500 },
  { name: 'Bad', email: 'not-an-email', amount: 800 },
  { name: 'Opted', email: 'optout@school.org', amount: 1200 },
];

function makePreviewResponse(selectedIndices = [0, 1, 2, 3]) {
  const selected = new Set(selectedIndices);
  const recipients = SAMPLE_ROWS.map((row, idx) => {
    if (!selected.has(idx)) {
      return {
        row_index: idx,
        raw_email: row.email,
        normalized_email: row.email,
        masked_recipient: row.email,
        status: 'unchecked',
        reason: 'Excluded by sender',
      };
    }
    if (idx === 2) {
      return {
        row_index: idx,
        raw_email: row.email,
        normalized_email: row.email,
        masked_recipient: 'n***',
        status: 'invalid',
        reason: 'Missing or invalid email address',
      };
    }
    if (idx === 3) {
      return {
        row_index: idx,
        raw_email: row.email,
        normalized_email: row.email,
        masked_recipient: 'op***@school.org',
        status: 'opted_out',
        reason: 'Recipient has opted out',
      };
    }
    return {
      row_index: idx,
      raw_email: row.email,
      normalized_email: row.email,
      masked_recipient: row.email,
      status: 'valid',
      reason: null,
    };
  });

  const validRecipients = recipients.filter((r) => r.status === 'valid');
  return {
    total_rows: SAMPLE_ROWS.length,
    valid_count: validRecipients.length,
    invalid_count: recipients.filter((r) => r.status === 'invalid').length,
    opted_out_count: recipients.filter((r) => r.status === 'opted_out').length,
    duplicate_count: 0,
    unchecked_count: recipients.filter((r) => r.status === 'unchecked').length,
    max_batch_size: 50,
    exceeds_batch_limit: false,
    samples: validRecipients.slice(0, 3).map((r) => ({
      row_index: r.row_index,
      recipient: r.normalized_email,
      masked_recipient: r.masked_recipient,
      subject: 'Friendly reminder',
      body: `Hi ${SAMPLE_ROWS[r.row_index].name}, Rs ${SAMPLE_ROWS[r.row_index].amount} is due.`,
    })),
    recipients,
  };
}

describe('RemindAllModal helpers', () => {
  it('auto-detects email column by name or value and counts remindable rows', () => {
    expect(detectEmailColumn(['student_id', 'parent_email', 'fee'], [])).toBe('parent_email');
    expect(
      detectEmailColumn(['col_a', 'col_b'], [{ col_a: 'Riya', col_b: 'riya@school.org' }]),
    ).toBe('col_b');
    expect(countRemindableRows(SAMPLE_COLUMNS, SAMPLE_ROWS)).toBe(4);
  });
});

describe('RemindAllModal', () => {
  it('loads preview samples, flags invalid and opted-out emails, and lets user untick recipients', async () => {
    fetchApi.mockImplementation((endpoint, options) => {
      if (endpoint === '/v1/reminders/preview') {
        const body = JSON.parse(options.body);
        return Promise.resolve(makePreviewResponse(body.selected_indices));
      }
      return Promise.resolve({});
    });

    render(
      <RemindAllModal
        workspaceId="ws-1"
        columns={SAMPLE_COLUMNS}
        rows={SAMPLE_ROWS}
        onClose={vi.fn()}
      />,
    );

    await waitFor(() => {
      expect(screen.getByText('Ready: 2')).toBeInTheDocument();
    });
    expect(screen.getByText('Invalid: 1')).toBeInTheDocument();
    expect(screen.getByText('Opted out: 1')).toBeInTheDocument();
    expect(screen.getByText(/Hi Riya, Rs 2000 is due./)).toBeInTheDocument();

    // Untick the first row (Riya)
    const firstCheckbox = screen.getByLabelText('Include row 1 (riya@school.org)');
    fireEvent.click(firstCheckbox);

    await waitFor(() => {
      expect(screen.getByText('Ready: 1')).toBeInTheDocument();
    });
    expect(screen.getByText('Excluded: 1')).toBeInTheDocument();
  });

  it('requires confirmation checkbox and shows sent, failed, and skipped summary after send', async () => {
    fetchApi.mockImplementation((endpoint, options) => {
      if (endpoint === '/v1/reminders/preview') {
        const body = JSON.parse(options.body);
        return Promise.resolve(makePreviewResponse(body.selected_indices));
      }
      if (endpoint === '/v1/reminders/send') {
        const body = JSON.parse(options.body);
        expect(body.confirmed).toBe(true);
        return Promise.resolve({
          sent_count: 2,
          failed_count: 0,
          skipped_invalid_count: 1,
          skipped_opted_out_count: 1,
          skipped_duplicate_count: 0,
          skipped_unchecked_count: 0,
          results: [],
        });
      }
      return Promise.resolve({});
    });

    render(
      <RemindAllModal
        workspaceId="ws-1"
        columns={SAMPLE_COLUMNS}
        rows={SAMPLE_ROWS}
        onClose={vi.fn()}
      />,
    );

    await waitFor(() => {
      expect(screen.getByText('Ready: 2')).toBeInTheDocument();
    });

    const sendBtn = screen.getByRole('button', { name: /Send reminders \(2\)/i });
    expect(sendBtn).toBeDisabled();

    fireEvent.click(screen.getByLabelText(/I reviewed the preview/i));
    expect(sendBtn).toBeEnabled();

    fireEvent.click(sendBtn);

    await waitFor(() => {
      expect(screen.getByRole('status')).toHaveTextContent('Sent: 2 | Failed: 0 | Skipped: 2');
    });
  });
});
