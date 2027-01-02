import { fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, expect, it, vi } from 'vitest';
import AskData from '../pages/AskData';
import { clearChatSessions } from '../hooks/useChatState';
import { fetchApi } from '../api/client';

vi.mock('../context/AppContext', () => ({
  useAppContext: () => ({
    activeWorkspaceId: 'sales',
    activeWorkspace: { id: 'sales', name: 'Sales' },
    refreshWorkspaces: vi.fn(),
  }),
}));
vi.mock('../context/AuthContext', () => ({
  useAuth: () => ({ user: { id: 'ada', workspace_role: 'owner' } }),
}));
vi.mock('../api/client', () => ({ fetchApi: vi.fn(), fetchApiBlob: vi.fn() }));

afterEach(() => {
  clearChatSessions();
  sessionStorage.clear();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

const page = () => {
  vi.stubGlobal('matchMedia', vi.fn().mockReturnValue({ matches: true }));
  Element.prototype.scrollIntoView = vi.fn();
  return render(
    <MemoryRouter>
      <AskData />
    </MemoryRouter>,
  );
};

function mockAnswer(record, questions = []) {
  fetchApi.mockReset().mockImplementation(async (url) => {
    if (String(url).endsWith('/questions')) return questions;
    if (String(url).endsWith('/generate'))
      return { status: 'pending_approval', pending_id: 'p', sql_hash: 'h' };
    return { record, presentation: { headline: 'Sales total' } };
  });
}

async function runQuestion(text) {
  fireEvent.change(screen.getByRole('textbox'), { target: { value: text } });
  fireEvent.click(screen.getByRole('button', { name: 'Run secure query' }));
  fireEvent.click(await screen.findByRole('button', { name: 'Share report' }));
  return screen.getByLabelText('Report text');
}

it('fills a suggested question without running it', async () => {
  mockAnswer({}, ['Show total sales by product.', 'How many records are in sales?']);
  page();
  const suggestion = await screen.findByRole('button', { name: 'Show total sales by product.' });
  fireEvent.click(suggestion);
  expect(screen.getByRole('textbox')).toHaveValue('Show total sales by product.');
  expect(fetchApi.mock.calls.every(([url]) => String(url).endsWith('/questions'))).toBe(true);
  expect(screen.queryByRole('region', { name: 'Suggested questions' })).not.toBeInTheDocument();
});

it('warns in the shared report when the query reached its row limit', async () => {
  mockAnswer({
    id: 'truncated',
    question: 'List sales',
    truncated: true,
    row_count: 500,
    columns: ['sales'],
    rows: [{ sales: 10 }, { sales: 20 }, { sales: 30 }, { sales: 40 }],
  });
  page();
  const editor = await runQuestion('List sales');
  expect(editor.value).toContain(
    'Partial result: only the first 500 rows are shown because the row limit was reached.',
  );
});

it('keeps the question and rows when warnings are very long', async () => {
  mockAnswer({
    id: 'long',
    question: 'Monthly sales by product',
    limitations: Array.from(
      { length: 12 },
      (_, i) => 'Limitation ' + i + ' ' + 'detail '.repeat(20),
    ),
    columns: ['product', 'sales'],
    rows: [{ product: 'Pen', sales: 755 }],
  });
  page();
  const editor = await runQuestion('Monthly sales by product');
  expect(editor.value.length).toBeLessThanOrEqual(950);
  expect(editor.value).toContain('Monthly sales by product');
  expect(editor.value).toContain('product: Pen · sales: 755');
  expect(editor.value).toContain('…');
});
