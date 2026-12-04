import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import React from 'react';
import PhotosPanel from '../components/PhotosPanel';
import { api } from '../api/client';
import type { PhotoMetadata } from '../types';

// Mock shadcn Dialog — rendered inline is still headlessui Transition-heavy in jsdom.
vi.mock('@/components/ui/dialog', () => ({
  Dialog: ({ children, open }: { children?: React.ReactNode; open: boolean }) =>
    open ? <div data-testid="dialog">{children}</div> : null,
  DialogContent: ({ children }: { children?: React.ReactNode }) => (
    <div data-testid="dialog-content">{children}</div>
  ),
  DialogTitle: ({ children }: { children?: React.ReactNode }) => (
    <div data-testid="dialog-title">{children}</div>
  ),
}));

vi.mock('../api/client', () => ({
  api: { fetchPhoto: vi.fn() },
}));

const mockApi = vi.mocked(api);

const photos: PhotoMetadata[] = [
  { id: 1, uri: '/api/v1/photos/1', captured_at: '2024-01-15T10:31:00', content_type: 'image/jpeg' },
  { id: 2, uri: '/api/v1/photos/2', captured_at: '2024-01-15T10:32:00', content_type: 'image/png' },
];

beforeEach(() => {
  vi.clearAllMocks();
});

describe('PhotosPanel', () => {
  it('fetches and displays a thumbnail per photo', async () => {
    mockApi.fetchPhoto.mockImplementation(id => Promise.resolve(`blob:photo-${id}`));
    render(<PhotosPanel photos={photos} />);
    await waitFor(() => {
      expect(screen.getAllByRole('img')).toHaveLength(2);
    });
    expect(mockApi.fetchPhoto).toHaveBeenCalledWith(1);
    expect(mockApi.fetchPhoto).toHaveBeenCalledWith(2);
    expect(screen.getAllByRole('button', { name: /view photo/i })).toHaveLength(2);
  });

  it('opens the dialog with the full-resolution image on thumbnail click', async () => {
    const user = userEvent.setup();
    mockApi.fetchPhoto.mockImplementation(id => Promise.resolve(`blob:photo-${id}`));
    render(<PhotosPanel photos={photos} />);
    await waitFor(() => {
      expect(screen.getAllByRole('img')).toHaveLength(2);
    });
    await user.click(screen.getAllByRole('button', { name: /view photo/i })[0]);
    const dialog = await screen.findByTestId('dialog');
    const fullImg = dialog.querySelector('img.photo-full');
    expect(fullImg).not.toBeNull();
    expect(fullImg).toHaveAttribute('src', 'blob:photo-1');
  });

  it('hides photos whose fetch fails', async () => {
    mockApi.fetchPhoto.mockImplementation(id =>
      id === 1 ? Promise.resolve('blob:photo-1') : Promise.reject(new Error('404')),
    );
    render(<PhotosPanel photos={photos} />);
    await waitFor(() => {
      expect(screen.getAllByRole('img')).toHaveLength(1);
    });
    expect(screen.getByRole('img')).toHaveAttribute('src', 'blob:photo-1');
  });

  it('renders nothing when every photo fails to fetch', async () => {
    mockApi.fetchPhoto.mockRejectedValue(new Error('404'));
    const { container } = render(<PhotosPanel photos={photos} />);
    await waitFor(() => {
      expect(mockApi.fetchPhoto).toHaveBeenCalledTimes(2);
    });
    expect(container).toBeEmptyDOMElement();
  });
});
