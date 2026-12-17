import { useEffect, useRef, useState } from 'react';

import { Camera, Film, Images, Plus, X } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { fetchModelAssets } from '@/api';
import { formatFileSize } from '@/utils';
import { addMaterialFiles, isVideoMaterial, MATERIAL_ACCEPT, materialSummary } from '@/utils/reconstructionMaterials';
import type { PhotoItem, ReconstructionCameraRelation, ReconstructionImageOrder, ReconstructionSelection } from '@/types';

import styles from './ReconstructionMaterials.module.css';

type Parent = NonNullable<ReconstructionSelection['parent']>;
interface Props {
  items: PhotoItem[];
  files: File[];
  parent?: Parent;
  imageOrder: ReconstructionImageOrder;
  cameraRelation: ReconstructionCameraRelation;
  onItems: (items: PhotoItem[]) => void;
  onFiles: (files: File[]) => void;
  onParent: (parent?: Parent) => void;
  onOrder: (order: ReconstructionImageOrder) => void;
  onRelation: (relation: ReconstructionCameraRelation) => void;
  disabled: boolean;
}

function MaterialPreview({ item }: { item: PhotoItem | File }) {
  const image = useRef<HTMLImageElement>(null);
  useEffect(() => {
    if (!image.current || !(item instanceof File) || isVideoMaterial(item)) return;
    const objectUrl = URL.createObjectURL(item);
    image.current.src = objectUrl;
    return () => URL.revokeObjectURL(objectUrl);
  }, [item]);
  if (item instanceof File && !isVideoMaterial(item)) return <img ref={image} alt="" decoding="async" />;
  const src = item instanceof File ? undefined : item.thumb_url ?? item.poster_url;
  if (src) return <img src={src} alt="" decoding="async" />;
  return (item instanceof File ? isVideoMaterial(item) : item.media_type === 'video')
    ? <Film size={18} /> : <Images size={18} />;
}

export function ReconstructionMaterials({
  items, files, parent, imageOrder, cameraRelation, disabled, onItems, onFiles, onParent, onOrder, onRelation,
}: Props) {
  const { t } = useTranslation();
  const input = useRef<HTMLInputElement>(null);
  const [drag, setDrag] = useState(false);
  const [skipped, setSkipped] = useState(0);
  const [choosing, setChoosing] = useState(false);
  const [parents, setParents] = useState<Parent[]>();
  const [failed, setFailed] = useState(false);
  const summary = materialSummary(items, files, Boolean(parent));
  const all = [...items, ...files];

  useEffect(() => {
    if (!choosing || parents) return;
    const controller = new AbortController();
    const load = async () => {
      const found: Parent[] = [];
      let cursor: string | null = null;
      do {
        const page = await fetchModelAssets({ limit: 100, cursor }, { signal: controller.signal });
        found.push(...page.items.filter((asset) => asset.available && asset.reshoot_kind));
        cursor = page.next_cursor;
      } while (cursor && !controller.signal.aborted);
      if (!controller.signal.aborted) setParents(found);
    };
    void load().catch(() => { if (!controller.signal.aborted) setFailed(true); });
    return () => controller.abort();
  }, [choosing, parents]);

  const add = (incoming: FileList | null) => {
    if (!incoming || disabled) return;
    const result = addMaterialFiles(files, Array.from(incoming));
    setSkipped(result.skipped);
    onFiles(result.files);
  };
  const remove = (item: PhotoItem | File) => {
    if (item instanceof File) onFiles(files.filter((file) => file !== item));
    else onItems(items.filter((other) => other.id !== item.id));
    setSkipped(0);
  };
  return (
    <fieldset className={styles.root} disabled={disabled}>
      {parent ? (
        <div className={styles.parent}>
          {parent.thumb_url ? <img src={parent.thumb_url} alt="" /> : <Camera size={20} />}
          <div>
            <strong>{parent.name}</strong>
            <span>{t(parent.reshoot_kind === 'incremental' ? 'reconstruction.continueHint' : 'reconstruction.rebuildHint')}</span>
          </div>
          <button type="button" onClick={() => { onParent(); setChoosing(false); }} aria-label={t('reconstruction.removeParent')}>
            <X size={16} />
          </button>
        </div>
      ) : (
        <div className={styles.line}>
          <strong>{t('reconstruction.materials')}</strong>
          <button type="button" onClick={() => { setChoosing(!choosing); setFailed(false); }} aria-expanded={choosing}>
            <Camera size={14} />{t(choosing ? 'cancel' : 'reconstruction.chooseParent')}
          </button>
        </div>
      )}
      {choosing && !parent && (
        <select
          aria-label={t('reconstruction.chooseParent')}
          value=""
          onChange={(event) => onParent(parents?.find((asset) => asset.id === event.target.value))}
        >
          <option value="" disabled>
            {t(failed ? 'reconstruction.loadFailed' : !parents ? 'loading'
              : parents.length ? 'reconstruction.chooseParent' : 'reconstruction.noParents')}
          </option>
          {parents?.map((asset) => <option key={asset.id} value={asset.id}>{asset.name}</option>)}
        </select>
      )}
      <button
        type="button"
        className={[styles.drop, drag && styles.drag].filter(Boolean).join(' ')}
        onClick={() => input.current?.click()}
        onDragOver={(event) => { event.preventDefault(); event.stopPropagation(); setDrag(true); }}
        onDragLeave={() => setDrag(false)}
        onDrop={(event) => {
          event.preventDefault();
          event.stopPropagation();
          setDrag(false);
          add(event.dataTransfer.files);
        }}
      >
        {summary.total ? <Plus size={18} /> : <Images size={23} />}
        <span>
          <strong>{t(summary.total ? 'reconstruction.addMore' : 'reconstruction.drop')}</strong>
          <small>{summary.total ? t('reconstruction.count', { ...summary, size: formatFileSize(summary.bytes) })
            : t('reconstruction.formats')}</small>
        </span>
      </button>
      <input type="file" ref={input} accept={MATERIAL_ACCEPT} hidden multiple
        onChange={(event) => { add(event.target.files); event.target.value = ''; }} />
      {all.length > 0 && (
        <div className={styles.strip}>
          {all.slice(0, 10).map((item) => (
            <button
              type="button"
              key={item instanceof File ? JSON.stringify([item.name, item.size, item.lastModified]) : item.id}
              onClick={() => remove(item)}
              aria-label={t('reconstruction.remove', { name: item.name })}
              title={item.name}
            >
              <MaterialPreview item={item} />
              <X size={13} />
            </button>
          ))}
          {all.length > 10 && <span>+{all.length - 10}</span>}
        </div>
      )}
      {all.length > 0 && (
        <details className={styles.list}>
          <summary>{t('reconstruction.review', { count: all.length })}</summary>
          <div>
            <button type="button" onClick={() => { onItems([]); onFiles([]); setSkipped(0); }}>{t('reconstruction.clear')}</button>
            {all.map((item, index) => (
              <button type="button" key={index} onClick={() => remove(item)} aria-label={t('reconstruction.remove', { name: item.name })}>
                <span>{item.name}</span><X size={14} />
              </button>
            ))}
          </div>
        </details>
      )}
      {summary.tooLarge ? <p className={styles.warning}>{t('reconstruction.limits')}</p> : null}
      {skipped > 0 && <p className={styles.warning}>{t('reconstruction.skipped', { count: skipped })}</p>}
      <p>{t(parent ? 'reconstruction.overlap' : summary.photos > 0 && summary.photos < 30 && !summary.videos
        ? 'reconstruction.smallSet' : 'reconstruction.captureHint')}</p>
      {(summary.photos > 1 || parent?.reshoot_kind === 'incremental') && (
        <div className={styles.options}>
          {summary.photos > 1 && (
            <label>
              {t('reconstruction.order')}
              <select value={imageOrder} onChange={(event) => onOrder(event.target.value as ReconstructionImageOrder)}>
                <option value="auto">{t('reconstruction.auto')}</option>
                <option value="sequential">{t('reconstruction.sequence')}</option>
                <option value="exhaustive" disabled={summary.photos > 450}>{t('reconstruction.exhaustive')}</option>
              </select>
            </label>
          )}
          {parent?.reshoot_kind === 'incremental' && (
            <label>
              {t('reconstruction.camera')}
              <select value={cameraRelation} onChange={(event) => onRelation(event.target.value as ReconstructionCameraRelation)}>
                <option value="auto">{t('reconstruction.calibrate')}</option>
                <option value="same">{t('reconstruction.same')}</option>
              </select>
            </label>
          )}
        </div>
      )}
    </fieldset>
  );
}
