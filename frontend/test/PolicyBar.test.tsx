import { describe, it, expect, vi, beforeEach } from 'vitest';
import { act, render, screen, waitFor, fireEvent } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import PolicyBar from '../src/components/PolicyBar';

const MOCK_MODELS = {
  models: [
    { id: 'dreamzero-v1', name: 'DreamZero', type: 'robotics' },
    { id: 'model-b', name: 'Model B', type: 'robotics' },
  ],
};

const catalogResponse = (body: unknown, status = 200) =>
  ({ ok: status >= 200 && status < 300, status, json: async () => body }) as Response;

const defaultProps = {
  isSidebarOpen: true,
  onToggleSidebar: vi.fn(),
  selectedModel: '',
  onSelectModel: vi.fn(),
  policyStatus: 'disconnected',
  policyError: '',
};

describe('PolicyBar', () => {
  let onSelectModel: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    vi.restoreAllMocks();
    onSelectModel = vi.fn();
  });

  it('shows loading spinner initially', () => {
    vi.spyOn(global, 'fetch').mockReturnValue(new Promise(() => {}));
    render(<PolicyBar {...defaultProps} onSelectModel={onSelectModel} />);
    expect(screen.getByLabelText('Loading models')).toBeInTheDocument();
  });

  it('keeps the last good catalog when a refresh fails', async () => {
    vi.useFakeTimers();
    try {
      const fetchSpy = vi.spyOn(global, 'fetch')
        .mockResolvedValueOnce(catalogResponse({ refreshMs: 5000, models: MOCK_MODELS.models }))
        .mockResolvedValueOnce(catalogResponse({ models: [] }, 503));
      render(<PolicyBar {...defaultProps} onSelectModel={onSelectModel} />);
      await act(async () => { await Promise.resolve(); });
      expect(screen.getByText('DreamZero')).toBeInTheDocument();
      await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
      expect(screen.getByText('DreamZero')).toBeInTheDocument();
      expect(fetchSpy).toHaveBeenCalledTimes(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it('stops polling when the catalog rejects authorization', async () => {
    vi.useFakeTimers();
    try {
      const fetchSpy = vi.spyOn(global, 'fetch')
        .mockResolvedValueOnce(catalogResponse({ refreshMs: 5000, models: MOCK_MODELS.models }))
        .mockResolvedValueOnce(catalogResponse({ models: [] }, 401));
      render(<PolicyBar {...defaultProps} onSelectModel={onSelectModel} />);
      await act(async () => { await Promise.resolve(); });
      await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
      await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
      expect(fetchSpy).toHaveBeenCalledTimes(2);
      expect(screen.getByText('DreamZero')).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it('stops polling when the catalog disables refreshes', async () => {
    vi.useFakeTimers();
    try {
      const fetchSpy = vi.spyOn(global, 'fetch')
        .mockResolvedValue(catalogResponse({ refreshMs: 0, models: MOCK_MODELS.models }));
      render(<PolicyBar {...defaultProps} onSelectModel={onSelectModel} />);
      await act(async () => { await Promise.resolve(); });
      await act(async () => { await vi.advanceTimersByTimeAsync(15000); });
      expect(fetchSpy).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it('aborts the in-flight catalog request on unmount', async () => {
    const fetchSpy = vi.spyOn(global, 'fetch').mockReturnValue(new Promise(() => {}));
    const view = render(<PolicyBar {...defaultProps} onSelectModel={onSelectModel} />);
    await act(async () => { await Promise.resolve(); });
    const signal = fetchSpy.mock.calls[0][1]?.signal as AbortSignal;
    expect(signal.aborted).toBe(false);
    view.unmount();
    expect(signal.aborted).toBe(true);
  });

  it('blanks the selection when the refreshed catalog no longer contains it', async () => {
    vi.useFakeTimers();
    try {
      vi.spyOn(global, 'fetch')
        .mockResolvedValueOnce(catalogResponse({ refreshMs: 5000, models: MOCK_MODELS.models }))
        .mockResolvedValueOnce(catalogResponse({ refreshMs: 5000, models: [
          { id: 'model-b', name: 'Model B', type: 'robotics' },
        ] }));
      render(<PolicyBar {...defaultProps} selectedModel="dreamzero-v1" onSelectModel={onSelectModel} />);
      await act(async () => { await Promise.resolve(); });
      const select = screen.getByLabelText('Select policy') as HTMLSelectElement;
      expect(select.value).toBe('dreamzero-v1');
      await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
      expect(select.value).toBe('');
    } finally {
      vi.useRealTimers();
    }
  });

  it('refreshes discovered options and disables unavailable policies without selecting them', async () => {    vi.useFakeTimers();
    try {
      vi.spyOn(global, 'fetch')
        .mockResolvedValueOnce(catalogResponse({ refreshMs: 5000, models: [
          { id: 'old', name: 'Prior version', type: 'robotics' },
        ] }))
        .mockResolvedValueOnce(catalogResponse({ refreshMs: 5000, models: [
          { id: 'new', name: 'Policy · v2', type: 'robotics', availability: 'scaled_to_zero' },
        ] }));
      const view = render(<PolicyBar {...defaultProps} onSelectModel={onSelectModel} />);
      await act(async () => { await Promise.resolve(); });
      expect(screen.getByRole('option', { name: 'Prior version' })).toBeInTheDocument();
      await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
      expect(screen.queryByRole('option', { name: 'Prior version' })).not.toBeInTheDocument();
      expect(screen.getByRole('option', { name: 'Policy · v2 (Scaled to zero)' })).toBeDisabled();
      fireEvent.change(screen.getByLabelText('Select policy'), { target: { value: 'new' } });
      expect(onSelectModel).not.toHaveBeenCalled();
      view.unmount();
    } finally {
      vi.useRealTimers();
    }
  });

  it('renders model options after fetch', async () => {
    vi.spyOn(global, 'fetch').mockResolvedValue(catalogResponse(MOCK_MODELS));

    render(<PolicyBar {...defaultProps} selectedModel="dreamzero-v1" onSelectModel={onSelectModel} />);

    await waitFor(() => {
      expect(screen.getByText('DreamZero')).toBeInTheDocument();
    });
    expect(screen.getByText('Model B')).toBeInTheDocument();
  });

  it('does not auto-select a model when selectedModel is empty', async () => {
    vi.spyOn(global, 'fetch').mockResolvedValue(catalogResponse(MOCK_MODELS));

    render(<PolicyBar {...defaultProps} onSelectModel={onSelectModel} />);

    await waitFor(() => {
      expect(screen.getByText('DreamZero')).toBeInTheDocument();
    });
    expect(onSelectModel).not.toHaveBeenCalled();
  });

  it('does not auto-select when selectedModel is provided', async () => {
    vi.spyOn(global, 'fetch').mockResolvedValue(catalogResponse(MOCK_MODELS));

    render(<PolicyBar {...defaultProps} selectedModel="model-b" onSelectModel={onSelectModel} />);

    await waitFor(() => {
      expect(screen.getByText('DreamZero')).toBeInTheDocument();
    });
    expect(onSelectModel).not.toHaveBeenCalled();
  });

  it('shows placeholder option when no models available', async () => {
    vi.spyOn(global, 'fetch').mockResolvedValue(catalogResponse({ models: [] }));

    render(<PolicyBar {...defaultProps} onSelectModel={onSelectModel} />);

    await waitFor(() => {
      expect(screen.getByText('— Select model —')).toBeInTheDocument();
    });
  });

  it('handles fetch error gracefully', async () => {
    vi.spyOn(global, 'fetch').mockRejectedValue(new Error('Network error'));

    render(<PolicyBar {...defaultProps} onSelectModel={onSelectModel} />);

    await waitFor(() => {
      expect(screen.getByText('— Select model —')).toBeInTheDocument();
    });
  });

  it('calls onSelectModel on change', async () => {
    vi.spyOn(global, 'fetch').mockResolvedValue(catalogResponse(MOCK_MODELS));

    render(<PolicyBar {...defaultProps} selectedModel="dreamzero-v1" onSelectModel={onSelectModel} />);

    await waitFor(() => {
      expect(screen.getByText('DreamZero')).toBeInTheDocument();
    });

    fireEvent.change(screen.getByLabelText('Select policy'), { target: { value: 'model-b' } });
    expect(onSelectModel).toHaveBeenCalledWith('model-b');
  });

  it('fetches from correct API endpoint', async () => {
    const fetchSpy = vi.spyOn(global, 'fetch').mockResolvedValue(catalogResponse(MOCK_MODELS));

    render(<PolicyBar {...defaultProps} onSelectModel={onSelectModel} />);

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith('/api/models?type=robotics', { signal: expect.any(AbortSignal) });
    });
  });

  it('renders sidebar toggle button', () => {
    vi.spyOn(global, 'fetch').mockReturnValue(new Promise(() => {}));
    render(<PolicyBar {...defaultProps} />);
    expect(screen.getByLabelText('Toggle sidebar')).toBeInTheDocument();
  });

  it('calls onToggleSidebar when toggle button is clicked', async () => {
    const onToggle = vi.fn();
    const user = userEvent.setup();
    vi.spyOn(global, 'fetch').mockReturnValue(new Promise(() => {}));
    render(<PolicyBar {...defaultProps} onToggleSidebar={onToggle} />);

    await user.click(screen.getByLabelText('Toggle sidebar'));
    expect(onToggle).toHaveBeenCalledOnce();
  });

  it('sets aria-expanded based on isSidebarOpen', () => {
    vi.spyOn(global, 'fetch').mockReturnValue(new Promise(() => {}));
    const { rerender } = render(<PolicyBar {...defaultProps} isSidebarOpen={true} />);
    expect(screen.getByLabelText('Toggle sidebar')).toHaveAttribute('aria-expanded', 'true');

    rerender(<PolicyBar {...defaultProps} isSidebarOpen={false} />);
    expect(screen.getByLabelText('Toggle sidebar')).toHaveAttribute('aria-expanded', 'false');
  });

  it('shows policy status label', async () => {
    vi.spyOn(global, 'fetch').mockResolvedValue(catalogResponse(MOCK_MODELS));

    render(<PolicyBar {...defaultProps} policyStatus="connected" />);

    await waitFor(() => {
      expect(screen.getByText('Connected')).toBeInTheDocument();
    });
  });

  it('shows Not connected label when disconnected', async () => {
    vi.spyOn(global, 'fetch').mockResolvedValue(catalogResponse(MOCK_MODELS));

    render(<PolicyBar {...defaultProps} policyStatus="disconnected" />);

    await waitFor(() => {
      expect(screen.getByText('Not connected')).toBeInTheDocument();
    });
  });

  it('shows Connecting label when connecting', async () => {
    vi.spyOn(global, 'fetch').mockResolvedValue(catalogResponse(MOCK_MODELS));

    render(<PolicyBar {...defaultProps} policyStatus="connecting" />);

    await waitFor(() => {
      expect(screen.getByText('Connecting…')).toBeInTheDocument();
    });
  });

  it('shows error-specific label on error status', async () => {
    vi.spyOn(global, 'fetch').mockResolvedValue(catalogResponse(MOCK_MODELS));

    render(<PolicyBar {...defaultProps} policyStatus="error" policyError="server_not_found" />);

    await waitFor(() => {
      expect(screen.getByText('Server not found')).toBeInTheDocument();
    });
  });

  it('shows Connection failed for unknown error', async () => {
    vi.spyOn(global, 'fetch').mockResolvedValue(catalogResponse(MOCK_MODELS));

    render(<PolicyBar {...defaultProps} policyStatus="error" policyError="something_unknown" />);

    await waitFor(() => {
      expect(screen.getByText('Connection failed')).toBeInTheDocument();
    });
  });
});
