import { useEffect, useRef, useState } from 'react';
import { Dialog, DialogContent, DialogTitle } from './ui/dialog';
import { api } from '../api/client';
import { formatDateTime } from '../utils/format';
import type { PhotoMetadata } from '../types';

interface PhotosPanelProps {
  photos: PhotoMetadata[];
}

/** Photos captured during this recording's time window.
 *
 * Each photo's bytes are fetched once (Bearer-authenticated, so a plain
 * `src=URL` will not work) and cached as a blob object URL; the same URL backs
 * the grid thumbnail and the full-size dialog. Photos whose fetch fails are
 * hidden silently — a broken thumbnail in a grid is not worth UI state.
 */
export default function PhotosPanel({ photos }: PhotosPanelProps) {
  // photo id → blob object URL (state so renders follow cache writes)
  const [urls, setUrls] = useState<Record<number, string>>({});
  const [failed, setFailed] = useState<Set<number>>(() => new Set());
  const [selected, setSelected] = useState<PhotoMetadata | null>(null);
  const blobCache = useRef(new Map<number, string>());

  useEffect(() => {
    let cancelled = false;
    photos.forEach(photo => {
      if (blobCache.current.has(photo.id)) return;
      api.fetchPhoto(photo.id)
        .then(url => {
          if (cancelled) {
            if (typeof URL.revokeObjectURL === 'function') URL.revokeObjectURL(url);
            return;
          }
          blobCache.current.set(photo.id, url);
          setUrls(prev => ({ ...prev, [photo.id]: url }));
        })
        .catch(() => {
          if (!cancelled) setFailed(prev => new Set(prev).add(photo.id));
        });
    });
    return () => { cancelled = true; };
  }, [photos]);

  // Revoke every blob URL on unmount (jsdom lacks revokeObjectURL — guard it)
  useEffect(() => () => {
    if (typeof URL.revokeObjectURL !== 'function') return;
    for (const url of blobCache.current.values()) URL.revokeObjectURL(url);
  }, []);

  const visible = photos.filter(p => urls[p.id] && !failed.has(p.id));
  if (visible.length === 0) return null;

  const altFor = (photo: PhotoMetadata) =>
    `Photo captured ${formatDateTime(photo.captured_at)}`;

  return (
    <div className="photos-panel">
      <h3>Photos</h3>
      <div className="photos-grid">
        {visible.map(photo => (
          <button
            key={photo.id}
            type="button"
            className="photo-thumb"
            onClick={() => setSelected(photo)}
            aria-label={`View photo captured ${formatDateTime(photo.captured_at)}`}
          >
            <img src={urls[photo.id]} alt={altFor(photo)} />
          </button>
        ))}
      </div>
      <Dialog open={selected !== null} onOpenChange={open => { if (!open) setSelected(null); }}>
        <DialogContent className="photo-dialog-content">
          <DialogTitle>
            {selected ? `Photo — ${formatDateTime(selected.captured_at)}` : 'Photo'}
          </DialogTitle>
          {selected && (
            <img className="photo-full" src={urls[selected.id] ?? selected.uri} alt={altFor(selected)} />
          )}
        </DialogContent>
      </Dialog>
    </div>
  );
}
