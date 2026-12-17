import type { PhotoItem } from '@/types/photoGallery';

export const MATERIAL_ACCEPT = '.jpg,.jpeg,.png,.webp,.mp4,.m4v,.mov,.webm,.mkv';
const ALLOWED = /\.(jpe?g|png|webp|mp4|m4v|mov|webm|mkv)$/i;
const VIDEO = /\.(mp4|m4v|mov|webm|mkv)$/i;

export function isVideoMaterial(file: File) {
  return VIDEO.test(file.name);
}

export function addMaterialFiles(current: File[], added: File[]) {
  const unique = new Map<string, File>();
  let skipped = 0;
  for (const file of [...current, ...added]) {
    const key = JSON.stringify([file.name, file.size, file.lastModified]);
    if (!ALLOWED.test(file.name) || !file.size || unique.has(key)) {
      skipped += 1;
      continue;
    }
    unique.set(key, file);
  }
  return { files: Array.from(unique.values()), skipped };
}

export function materialSummary(items: PhotoItem[], files: File[], hasParent: boolean) {
  const total = items.length + files.length;
  const videos = items.filter((item) => item.media_type === 'video').length + files.filter(isVideoMaterial).length;
  const bytes = files.reduce((sum, file) => sum + file.size, 0)
    + items.reduce((sum, item) => sum + (item.size ?? 0), 0);
  const tooLarge = total > 1200 || videos > 16 || bytes > 10 * 1024 ** 3
    || files.some((file) => file.size > (isVideoMaterial(file) ? 4096 : 128) * 1024 ** 2);
  const ready = !tooLarge && total > 0 && (hasParent || videos > 0 || total >= 2);
  return { total, photos: total - videos, videos, bytes, tooLarge, ready };
}
