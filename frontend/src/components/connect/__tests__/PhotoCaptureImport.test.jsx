import { act, fireEvent, render, screen } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import PhotoCaptureImport from '../PhotoCaptureImport';
import { fetchApi } from '../../../api/client';

vi.mock('../../../api/client', () => ({
  fetchApi: vi.fn(),
}));

const samplePhoto = () => new File(['fake-png-bytes'], 'register.png', { type: 'image/png' });

describe('PhotoCaptureImport', () => {
  beforeEach(() => {
    fetchApi.mockReset();
  });

  it('provides both photo upload and mobile camera capture inputs', () => {
    render(<PhotoCaptureImport />);
    const cameraInput = document.getElementById('photoCamera');
    expect(cameraInput).not.toBeNull();
    expect(cameraInput).toHaveAttribute('accept', 'image/*');
    expect(cameraInput).toHaveAttribute('capture', 'environment');

    const uploadInput = document.getElementById('photoUpload');
    expect(uploadInput).not.toBeNull();
    expect(uploadInput).toHaveAttribute('accept', 'image/jpeg,image/png,image/webp');
  });

  it('extracts a table, lets the user edit columns/cells/rows, and saves on confirm', async () => {
    const onSaved = vi.fn();
    fetchApi
      .mockResolvedValueOnce({
        suggested_table_name: 'daily_sales',
        columns: ['Date', 'Item', 'Amount'],
        rows: [
          ['12/03/2026', 'चाय / Chai', '₹250'],
          ['13/03/2026', 'Atta', '₹400'],
        ],
        low_confidence: [{ row: 1, col: 2, reason: 'Smudged digit' }],
        notes: ['One digit looked smudged'],
      })
      .mockResolvedValueOnce({
        id: 'ws-photo-1',
        name: 'daily sales',
        source_type: 'spreadsheet',
      });

    render(<PhotoCaptureImport onSaved={onSaved} />);

    fireEvent.change(document.getElementById('photoUpload'), {
      target: { files: [samplePhoto()] },
    });

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /extract table/i }));
    });

    expect(
      await screen.findByRole('heading', { name: /review extracted table/i }),
    ).toBeInTheDocument();
    expect(screen.getByText(/1 cell looked unclear/i)).toBeInTheDocument();

    // Flagged cell has data-low-confidence="true"
    const flaggedInput = screen.getByLabelText('Row 2, Amount');
    expect(flaggedInput).toHaveAttribute('data-low-confidence', 'true');

    // Rename column 3 and fix the flagged cell
    fireEvent.change(screen.getByLabelText('Column 3 name'), {
      target: { value: 'Total' },
    });
    fireEvent.change(screen.getByLabelText('Row 2, Total'), {
      target: { value: '₹450' },
    });
    expect(screen.getByLabelText('Row 2, Total')).not.toHaveAttribute('data-low-confidence');

    // Add a row and fill it, then delete row 1
    fireEvent.click(screen.getByRole('button', { name: /add row/i }));
    fireEvent.change(screen.getByLabelText('Row 3, Date'), {
      target: { value: '14/03/2026' },
    });
    fireEvent.change(screen.getByLabelText('Row 3, Item'), {
      target: { value: 'Milk' },
    });
    fireEvent.change(screen.getByLabelText('Row 3, Total'), {
      target: { value: '₹60' },
    });

    fireEvent.click(screen.getByRole('button', { name: 'Delete row 1' }));

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /save as table/i }));
    });

    expect(fetchApi).toHaveBeenCalledTimes(2);
    const [confirmUrl, confirmOpts] = fetchApi.mock.calls[1];
    expect(confirmUrl).toBe('/workspaces/photo/confirm');
    const sent = JSON.parse(confirmOpts.body);
    expect(sent.columns).toEqual(['Date', 'Item', 'Total']);
    expect(sent.rows).toEqual([
      ['13/03/2026', 'Atta', '₹450'],
      ['14/03/2026', 'Milk', '₹60'],
    ]);
    expect(onSaved).toHaveBeenCalledWith(
      { id: 'ws-photo-1', name: 'daily sales', source_type: 'spreadsheet' },
      { addedToCompany: false },
    );
  });

  it('shows a clear error when photo capture is not configured', async () => {
    fetchApi.mockRejectedValueOnce(new Error('Photo capture is not configured.'));

    render(<PhotoCaptureImport />);
    fireEvent.change(document.getElementById('photoUpload'), {
      target: { files: [samplePhoto()] },
    });

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /extract table/i }));
    });

    expect(await screen.findByRole('alert')).toHaveTextContent('Photo capture is not configured.');
  });
});
