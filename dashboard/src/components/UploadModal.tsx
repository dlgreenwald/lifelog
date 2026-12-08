import { useState, useRef, useCallback } from 'react';
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogFooter,
} from '@/components/ui/dialog';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { api } from '../api/client';

interface UploadModalProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** Called after a successful upload — lets the parent refresh recordings. */
  onUploaded?: () => void;
}

const ACCEPTED_EXTENSIONS = '.m4a,.mp3,.wav,.3gp,.aac,.amr,.ogg,.opus,.flac,.caf';
const ACCEPTED_IMAGE_EXTENSIONS = 'image/*,.heic,.heif';

function toDatetimeLocal(date: Date): string {
  const pad = (n: number) => String(n).padStart(2, '0');
  const d = date;
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function datetimeLocalToEpoch(value: string): number {
  // Parse as local time and convert to UTC epoch seconds
  const [datePart, timePart] = value.split('T');
  const [year, month, day] = datePart.split('-').map(Number);
  const [hour, minute] = timePart.split(':').map(Number);
  const d = new Date(year, month - 1, day, hour, minute);
  return Math.floor(d.getTime() / 1000);
}

export default function UploadModal({ open, onOpenChange, onUploaded }: UploadModalProps) {
  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [selectedImages, setSelectedImages] = useState<File[]>([]);
  const [recordedAt, setRecordedAt] = useState<string>(toDatetimeLocal(new Date()));
  const [isDragging, setIsDragging] = useState(false);
  const [isDraggingImages, setIsDraggingImages] = useState(false);
  const [isUploading, setIsUploading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  /** Summary of a partially-failed photo batch; keeps the modal open so it is visible. */
  const [photoSummary, setPhotoSummary] = useState<string | null>(null);

  const fileInputRef = useRef<HTMLInputElement>(null);
  const imagesInputRef = useRef<HTMLInputElement>(null);

  const handleDragOver = useCallback((e: React.DragEvent) => {
    e.preventDefault();
    setIsDragging(true);
  }, []);

  const handleDragLeave = useCallback((e: React.DragEvent) => {
    e.preventDefault();
    setIsDragging(false);
  }, []);

  const handleDrop = useCallback((e: React.DragEvent) => {
    e.preventDefault();
    setIsDragging(false);
    const file = e.dataTransfer.files?.[0];
    if (file) {
      setSelectedFile(file);
      setError(null);
    }
  }, []);

  const handleFileChange = useCallback((e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (file) {
      setSelectedFile(file);
      setError(null);
    }
  }, []);

  const handleFileClick = useCallback(() => {
    fileInputRef.current?.click();
  }, []);

  const handleImagesChange = useCallback((e: React.ChangeEvent<HTMLInputElement>) => {
    setSelectedImages(Array.from(e.target.files ?? []));
    setError(null);
  }, []);

  const handleImagesDragOver = useCallback((e: React.DragEvent) => {
    e.preventDefault();
    setIsDraggingImages(true);
  }, []);

  const handleImagesDragLeave = useCallback((e: React.DragEvent) => {
    e.preventDefault();
    setIsDraggingImages(false);
  }, []);

  const handleImagesDrop = useCallback((e: React.DragEvent) => {
    e.preventDefault();
    setIsDraggingImages(false);
    const files = Array.from(e.dataTransfer.files ?? []);
    if (files.length > 0) {
      setSelectedImages(files);
      setError(null);
    }
  }, []);

  const handleImagesClick = useCallback(() => {
    imagesInputRef.current?.click();
  }, []);

  const handleSubmit = useCallback(async () => {
    if (!selectedFile) {
      setError('Please select an audio file.');
      return;
    }
    setError(null);
    setPhotoSummary(null);
    setIsUploading(true);
    try {
      const recordedAtEpoch = datetimeLocalToEpoch(recordedAt);
      await api.uploadRecording(selectedFile, recordedAtEpoch);

      // Upload photos after the recording succeeds. One image failing must
      // not abort the others; collect results and summarize. Each photo is
      // stamped INSIDE the recording's window (recorded_at + offset) so it
      // associates with the recording regardless of EXIF (maintainer
      // directive 2026-12-08: attached photos belong to the recording).
      let photoSummary: string | null = null;
      if (selectedImages.length > 0) {
        let uploaded = 0;
        let index = 0;
        for (const image of selectedImages) {
          try {
            await api.uploadPhoto(image, recordedAtEpoch + 1 + index);
            uploaded += 1;
          } catch {
            // Keep going with the remaining images.
          } finally {
            index += 1;
          }
        }
        if (uploaded < selectedImages.length) {
          photoSummary = `${uploaded}/${selectedImages.length} photos uploaded`;
        }
      }

      setSelectedFile(null);
      setSelectedImages([]);
      setRecordedAt(toDatetimeLocal(new Date()));
      setPhotoSummary(photoSummary);
      onUploaded?.();
      if (!photoSummary) {
        onOpenChange(false);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Upload failed.');
    } finally {
      setIsUploading(false);
    }
  }, [selectedFile, selectedImages, recordedAt, onOpenChange, onUploaded]);

  const handleOpenChange = useCallback((nextOpen: boolean) => {
    if (!nextOpen) {
      // Reset state when closing
      setSelectedFile(null);
      setSelectedImages([]);
      setError(null);
      setPhotoSummary(null);
      setIsDragging(false);
      setIsDraggingImages(false);
      setRecordedAt(toDatetimeLocal(new Date()));
    }
    onOpenChange(nextOpen);
  }, [onOpenChange]);

  return (
    <Dialog open={open} onOpenChange={handleOpenChange}>
      <DialogContent className="sm:max-w-md">
        <DialogHeader>
          <DialogTitle>Upload Recording</DialogTitle>
        </DialogHeader>

        <div className="space-y-4 py-2">
          {/* Start time */}
          <div className="space-y-1.5">
            <label htmlFor="recorded-at" className="text-sm font-medium">
              Recording start time
            </label>
            <Input
              id="recorded-at"
              type="datetime-local"
              value={recordedAt}
              onChange={(e) => setRecordedAt(e.target.value)}
              max={toDatetimeLocal(new Date())}
            />
          </div>

          {!selectedFile && (
            <p className="text-sm text-muted-foreground">
              Select an audio file below, then click Upload.
            </p>
          )}

          {/* Drop zone */}
          <div
            role="button"
            tabIndex={0}
            onClick={handleFileClick}
            onKeyDown={(e) => { if (e.key === 'Enter' || e.key === ' ') handleFileClick(); }}
            onDragOver={handleDragOver}
            onDragLeave={handleDragLeave}
            onDrop={handleDrop}
            className={`
              relative flex flex-col items-center justify-center gap-2 rounded-lg border-2 border-dashed p-6
              cursor-pointer transition-colors select-none
              ${isDragging
                ? 'border-primary bg-primary/5'
                : 'border-muted-foreground/30 hover:border-muted-foreground/60'}
              ${selectedFile ? 'border-primary/50 bg-primary/5' : ''}
            `}
          >
            <input
              ref={fileInputRef}
              type="file"
              accept={ACCEPTED_EXTENSIONS}
              className="sr-only"
              onChange={handleFileChange}
            />

            {selectedFile ? (
              <>
                <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" className="h-8 w-8 text-primary">
                  <path d="M9 18V5l12-2v13" />
                  <circle cx="6" cy="18" r="3" />
                  <circle cx="18" cy="16" r="3" />
                </svg>
                <p className="text-sm font-medium text-center">{selectedFile.name}</p>
                <p className="text-xs text-muted-foreground">
                  {(selectedFile.size / (1024 * 1024)).toFixed(2)} MB
                </p>
                <p className="text-xs text-muted-foreground">Click to change file</p>
              </>
            ) : (
              <>
                <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" className="h-8 w-8 text-muted-foreground">
                  <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4" />
                  <polyline points="17 8 12 3 7 8" />
                  <line x1="12" y1="3" x2="12" y2="15" />
                </svg>
                <p className="text-sm text-muted-foreground text-center">
                  Drop an audio file here, or <span className="text-primary font-medium">click to browse</span>
                </p>
                <p className="text-xs text-muted-foreground">
                  Supports M4A, MP3, WAV, 3GP, AAC, AMR, OGG, Opus, FLAC
                </p>
              </>
            )}
          </div>

          {/* Photos (optional) — drop zone mirroring the audio one */}
          <div className="space-y-1.5">
            <label htmlFor="photos-input" className="text-sm font-medium">
              Photos (optional)
            </label>
            <div
              role="button"
              tabIndex={0}
              onClick={handleImagesClick}
              onKeyDown={(e) => { if (e.key === 'Enter' || e.key === ' ') handleImagesClick(); }}
              onDragOver={handleImagesDragOver}
              onDragLeave={handleImagesDragLeave}
              onDrop={handleImagesDrop}
              data-testid="photos-dropzone"
              className={`
                relative flex flex-col items-center justify-center gap-2 rounded-lg border-2 border-dashed p-4
                cursor-pointer transition-colors select-none
                ${isDraggingImages
                  ? 'border-primary bg-primary/5'
                  : 'border-muted-foreground/30 hover:border-muted-foreground/60'}
                ${selectedImages.length > 0 ? 'border-primary/50 bg-primary/5' : ''}
              `}
            >
              <input
                ref={imagesInputRef}
                type="file"
                multiple
                accept={ACCEPTED_IMAGE_EXTENSIONS}
                className="sr-only"
                onChange={handleImagesChange}
              />

              {selectedImages.length > 0 ? (
                <>
                  <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" className="h-7 w-7 text-primary">
                    <rect x="3" y="3" width="18" height="18" rx="2" ry="2" />
                    <circle cx="8.5" cy="8.5" r="1.5" />
                    <polyline points="21 15 16 10 5 21" />
                  </svg>
                  <p className="text-sm font-medium text-center" data-testid="photos-selected">
                    {selectedImages.length} photo{selectedImages.length === 1 ? '' : 's'} selected
                    {` (${selectedImages.map((img) => img.name).join(', ')})`}
                  </p>
                  <p className="text-xs text-muted-foreground">Click to change photos</p>
                </>
              ) : (
                <>
                  <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" className="h-7 w-7 text-muted-foreground">
                    <rect x="3" y="3" width="18" height="18" rx="2" ry="2" />
                    <circle cx="8.5" cy="8.5" r="1.5" />
                    <polyline points="21 15 16 10 5 21" />
                  </svg>
                  <p className="text-sm text-muted-foreground text-center">
                    Drop photos here, or <span className="text-primary font-medium">click to browse</span>
                  </p>
                  <p className="text-xs text-muted-foreground">
                    JPEG, PNG, WebP, HEIC (converted on the server)
                  </p>
                </>
              )}
            </div>
          </div>

          {photoSummary && (
            <p className="text-sm text-destructive" role="status">{photoSummary}</p>
          )}

          {error && (
            <p className="text-sm text-destructive">{error}</p>
          )}
        </div>

        <DialogFooter>
          <Button
            variant="outline"
            onClick={() => handleOpenChange(false)}
            disabled={isUploading}
          >
            Cancel
          </Button>
          <Button
            onClick={handleSubmit}
            disabled={!selectedFile || isUploading}
          >
            {isUploading ? 'Uploading…' : 'Upload'}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
