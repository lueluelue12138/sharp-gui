import { useMemo, useRef, useState } from 'react';

import { useTranslation } from 'react-i18next';
import { Camera, Pencil } from 'lucide-react';

import { Button } from '@/components/common/Button';
import {
  CloudUploadIcon,
  CloseIcon,
  DeleteIcon,
  DownloadIcon,
  FormatIcon,
  ResetIcon,
  ShareIcon,
} from '@/components/common/Icons';
import { standardPhotoAccept, useImageDrop } from '@/hooks/useImageDrop';
import { selectCanGenerateModels, useAppStore } from '@/store';
import { canEditModelAsset, formatDate, formatFileSize, RECONSTRUCTION_PHASES, resolveModelAssetSource } from '@/utils';
import type { ModelAsset, ModelAssetProfileInput, ModelFormat } from '@/types';

import styles from './ModelAssetDetailsPanel.module.css';

interface ModelAssetDetailsPanelProps {
  asset: ModelAsset | null;
  saving: boolean;
  canWrite: boolean;
  canDelete: boolean;
  canEdit: boolean;
  preferredFormat: ModelFormat;
  onOpen: (asset: ModelAsset) => void;
  onEdit: (asset: ModelAsset) => void;
  onPreviewSource: (asset: ModelAsset) => void;
  onDownload: (asset: ModelAsset) => void;
  onExport: (asset: ModelAsset) => void;
  onDelete: (asset: ModelAsset) => void;
  onSaveProfile: (asset: ModelAsset, profile: ModelAssetProfileInput) => void;
  onUploadCover: (asset: ModelAsset, file: File) => void;
  onRefreshCover: (asset: ModelAsset) => void;
  onClose?: () => void;
}

type DetailsTab = 'details' | 'metadata';

function getCoverSrc(asset: ModelAsset): string | null {
  if (!asset.thumb_url) {
    return null;
  }
  if (asset.thumb_version == null) {
    return asset.thumb_url;
  }
  const separator = asset.thumb_url.includes('?') ? '&' : '?';
  return `${asset.thumb_url}${separator}v=${asset.thumb_version}`;
}

function formatFieldValue(value: unknown, fallback: string): string {
  if (value == null || value === '') {
    return fallback;
  }
  if (Array.isArray(value)) {
    return value.length > 0 ? value.join(', ') : fallback;
  }
  if (typeof value === 'object') {
    return JSON.stringify(value);
  }
  return String(value);
}

export function ModelAssetDetailsPanel({
  asset,
  saving,
  canWrite,
  canDelete,
  canEdit,
  preferredFormat,
  onOpen,
  onEdit,
  onPreviewSource,
  onDownload,
  onExport,
  onDelete,
  onSaveProfile,
  onUploadCover,
  onRefreshCover,
  onClose,
}: ModelAssetDetailsPanelProps) {
  const { t, i18n } = useTranslation();
  const canGenerate = useAppStore(selectCanGenerateModels);
  const openMaterials = useAppStore((state) => state.openMaterialReconstructionDialog);
  const coverInputRef = useRef<HTMLInputElement | null>(null);
  const [activeTab, setActiveTab] = useState<DetailsTab>('details');
  const [isEditing, setIsEditing] = useState(false);
  const [nameDraft, setNameDraft] = useState(asset?.name ?? '');
  const [tagsDraft, setTagsDraft] = useState(asset?.tags.join(', ') ?? '');
  const [noteDraft, setNoteDraft] = useState(asset?.note ?? '');
  const coverDrop = useImageDrop(([file]) => {
    if (asset) onUploadCover(asset, file);
  }, { accept: standardPhotoAccept, enabled: Boolean(asset && canWrite && !saving), passthrough: true });

  const coverSrc = asset ? getCoverSrc(asset) : null;
  const modelSource = asset ? resolveModelAssetSource(asset, preferredFormat) : null;
  const modelFile = modelSource?.file ?? asset?.files?.find((file) => file.primary) ?? asset?.files?.[0];
  const displaySize = modelSource?.size ?? asset?.primary_size ?? asset?.size ?? 0;
  const primaryFormat = (modelSource?.format ?? asset?.primary_format ?? asset?.formats?.[0] ?? 'ply').toUpperCase();
  const hasSourcePreview = Boolean(asset?.image_url || asset?.source_video_url);
  const generation = asset?.generation;
  const durationFields = generation?.phase_durations
    ? RECONSTRUCTION_PHASES.map((key) => [`reconTask.phases.${key}`, generation.phase_durations?.[key]] as const)
    : Object.entries(generation?.stage_durations ?? {}).map(([key, value]) => [`modelAssetGenerationStage.${key}`, value] as const);
  const formatDuration = (value: number) => {
    if (value < 60) return t('modelAssetDurationSeconds', { seconds: Number(value.toFixed(1)) });
    const total = Math.round(value);
    if (total < 3600) return t('modelAssetDurationMinutes', { minutes: Math.floor(total / 60), seconds: total % 60 });
    return t('modelAssetDurationHours', {
      hours: Math.floor(total / 3600), minutes: Math.floor((total % 3600) / 60), seconds: total % 60,
    });
  };
  const generationFields: [string, string][] = [];
  if (generation) {
    generationFields.push([
      t('modelAssetGenerationDuration'),
      typeof generation.duration_seconds === 'number' && Number.isFinite(generation.duration_seconds) && generation.duration_seconds >= 0
        ? formatDuration(generation.duration_seconds) : t('modelAssetNotRecorded'),
    ]);
    generationFields.push([t('modelAssetGenerationEngine'), [generation.engine, generation.engine_version].filter(Boolean).join(' ')]);
    if (generation.quality) generationFields.push([t('videoReconQualityLabel'), t(`videoReconQuality.${generation.quality}`)]);
    if (generation.source_width && generation.source_height) {
      generationFields.push([t('modelAssetGenerationInput'), `${generation.source_width} × ${generation.source_height}`]);
    }
    if (generation.extracted_frames != null && generation.registered_frames != null) {
      generationFields.push([t('modelAssetRegisteredFrames'), `${generation.registered_frames} / ${generation.extracted_frames}`]);
    }
    if (generation.camera_count) {
      generationFields.push([t('reconstruction.cameras'), String(generation.camera_count)]);
    }
    if (generation.previous_registered && generation.added_views) {
      generationFields.push([t('reconstruction.registeredNew'), `${generation.added_registered} / ${generation.added_views}`]);
      generationFields.push([t('reconstruction.method'), t(generation.initialization === 'parent'
        ? 'reconstruction.incremental' : 'reconstruction.rebuild')]);
    }
    if (generation.training_iterations) {
      generationFields.push([t('modelAssetTrainingIterations'), generation.training_iterations.toLocaleString(i18n.language)]);
    }
    if (generation.training_resolution) generationFields.push([t('modelAssetTrainingResolution'), `${generation.training_resolution} px`]);
    if (generation.device) generationFields.push([t('modelAssetGenerationDevice'), generation.device]);
  }
  const fields = useMemo(() => {
    if (!asset) {
      return [];
    }
    return [
      [t('modelAssetFileName'), modelFile?.filename ?? asset.name],
      [t('modelAssetFormat'), asset.formats.map((format) => format.toUpperCase()).join(', ')],
      [t('modelAssetSource'), t(`modelAssetSource${asset.source_type[0].toUpperCase()}${asset.source_type.slice(1)}`)],
      [t('modelAssetCreated'), asset.created_at ? formatDate(asset.created_at) : t('modelAssetUnknown')],
      [t('modelAssetModified'), asset.updated_at ? formatDate(asset.updated_at) : t('modelAssetUnknown')],
      [t('modelAssetSize'), formatFileSize(displaySize)],
      [t('modelAssetPoints'), formatFieldValue(asset.point_count, t('modelAssetUnknown'))],
      [t('modelAssetBoundingBox'), formatFieldValue(asset.bounding_box, t('modelAssetUnknown'))],
      [t('modelAssetCoordinateSystem'), asset.coordinate_system || t('modelAssetUnknown')],
      [t('modelAssetAttributes'), formatFieldValue(asset.attributes, t('modelAssetUnknown'))],
      [t('modelAssetCompression'), asset.compression || t('modelAssetUnknown')],
      [t('modelAssetVersion'), asset.version || t('modelAssetUnknown')],
      [t('modelAssetDescription'), asset.note || t('modelAssetNoDescription')],
    ];
  }, [asset, displaySize, modelFile?.filename, t]);

  const metadataEntries = useMemo(() => {
    if (!asset?.metadata) {
      return [];
    }
    return Object.entries(asset.metadata)
      .filter(([, value]) => value != null && value !== '')
      .slice(0, 24);
  }, [asset]);

  const handleSave = () => {
    if (!asset) {
      return;
    }
    onSaveProfile(asset, {
      display_name: nameDraft,
      tags: tagsDraft
        .split(',')
        .map((tag) => tag.trim())
        .filter(Boolean),
      note: noteDraft,
    });
  };

  const handleCoverChange = (event: React.ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    if (asset && file) {
      onUploadCover(asset, file);
    }
    event.target.value = '';
  };

  if (!asset) {
    return (
      <aside className={styles.panel}>
        <div className={styles.emptyPanel}>
          <div className={styles.emptyCube}>{t('modelAssetNoSelectionIcon')}</div>
          <h2>{t('modelAssetNoSelectionTitle')}</h2>
          <p>{t('modelAssetNoSelectionHint')}</p>
        </div>
      </aside>
    );
  }

  return (
    <aside className={styles.panel}>
      {onClose ? (
        <button
          className={styles.closeButton}
          type="button"
          aria-label={t('close')}
          data-tooltip={t('close')}
          onPointerDown={(event) => event.stopPropagation()}
          onClick={(event) => {
            event.stopPropagation();
            onClose();
          }}
        >
          <CloseIcon width={14} height={14} />
        </button>
      ) : null}

      <div className={styles.preview} {...(canWrite ? coverDrop : {})}>
        {hasSourcePreview ? (
          <button
            className={styles.previewMediaButton}
            type="button"
            aria-label={t('modelAssetPreview')}
            data-tooltip={t('modelAssetPreview')}
            onClick={() => onPreviewSource(asset)}
          >
            {coverSrc ? (
              <img src={coverSrc} alt={asset.name} className={styles.previewImage} />
            ) : (
              <div className={styles.previewFallback}>{primaryFormat}</div>
            )}
          </button>
        ) : (
          <div className={styles.previewMediaSurface}>
            {coverSrc ? (
              <img src={coverSrc} alt={asset.name} className={styles.previewImage} />
            ) : (
              <div className={styles.previewFallback}>{primaryFormat}</div>
            )}
          </div>
        )}
        {canWrite ? (
          <button
            className={styles.coverButton}
            type="button"
            onPointerDown={(event) => event.stopPropagation()}
            onClick={(event) => {
              event.stopPropagation();
              coverInputRef.current?.click();
            }}
            aria-label={t('modelAssetUploadCover')}
            data-tooltip={t('modelAssetUploadCover')}
          >
            <CloudUploadIcon width={15} height={15} />
          </button>
        ) : null}
        {canWrite && asset.thumbnail_kind === 'manual' ? (
          <button
            className={`${styles.coverButton} ${styles.restoreCoverButton}`}
            type="button"
            onPointerDown={(event) => event.stopPropagation()}
            onClick={(event) => {
              event.stopPropagation();
              onRefreshCover(asset);
            }}
            aria-label={t('modelAssetRestoreSystemCover')}
            data-tooltip={t('modelAssetRestoreSystemCover')}
          >
            <ResetIcon width={15} height={15} />
          </button>
        ) : null}
        <input
          ref={coverInputRef}
          type="file"
          accept={standardPhotoAccept}
          hidden
          onChange={handleCoverChange}
        />
        {coverDrop['data-image-drop-active'] && <span className={styles.coverDropHint} aria-hidden="true">{t('modelAssetUploadCover')}</span>}
      </div>

      <div className={styles.header}>
        {isEditing && canWrite ? (
          <div className={styles.editStack}>
            <label>
              <span>{t('modelAssetName')}</span>
              <input
                value={nameDraft}
                onChange={(event) => setNameDraft(event.target.value)}
                maxLength={120}
              />
            </label>
            <label>
              <span>{t('modelAssetTags')}</span>
              <input
                value={tagsDraft}
                onChange={(event) => setTagsDraft(event.target.value)}
                placeholder={t('modelAssetTagsPlaceholder')}
              />
            </label>
            <label>
              <span>{t('modelAssetNotes')}</span>
              <textarea
                value={noteDraft}
                onChange={(event) => setNoteDraft(event.target.value)}
                rows={3}
              />
            </label>
            <div className={styles.editActions}>
              <Button size="sm" variant="secondary" onClick={() => setIsEditing(false)}>
                {t('cancel')}
              </Button>
              <Button size="sm" onClick={handleSave} disabled={saving}>
                {saving ? t('saving') : t('save')}
              </Button>
            </div>
          </div>
        ) : (
          <>
            <div className={styles.titleRow}>
              <h2 data-tooltip={asset.name}>{asset.name}</h2>
              {canWrite ? (
                <button
                  className={styles.editButton}
                  type="button"
                  onClick={() => setIsEditing(true)}
                  aria-label={t('edit')}
                  data-tooltip={t('modelAssetEditProfile')}
                >
                  {t('edit')}
                </button>
              ) : null}
            </div>
            <div className={styles.summary}>
              <span data-tooltip={asset.formats.join(', ').toUpperCase()}>{primaryFormat}</span>
              <span data-tooltip={formatFileSize(displaySize)}>{formatFileSize(displaySize)}</span>
              <span>{t(`modelAssetSource${asset.source_type[0].toUpperCase()}${asset.source_type.slice(1)}`)}</span>
            </div>
          </>
        )}
      </div>

      <div className={[styles.actions, canEdit ? styles.actionsWithEditor : ''].join(' ')}>
        <Button size="sm" variant="secondary" icon={<FormatIcon />} disabled={!asset.available} onClick={() => onOpen(asset)}>
          {t('open')}
        </Button>
        {canEdit ? (
          <Button
            size="sm"
            variant="secondary"
            icon={<Pencil size={16} />}
            aria-label={t('modelAssetEditModel')}
            data-tooltip={t(canEditModelAsset(asset) ? 'modelAssetEditModel'
              : asset.available ? 'modelAssetEditUnsupported' : 'modelAssetOpenUnavailable')}
            disabled={!canEditModelAsset(asset)}
            onClick={() => onEdit(asset)}
          >
            {t('edit')}
          </Button>
        ) : null}
        <Button size="sm" variant="secondary" icon={<DownloadIcon />} disabled={!asset.available} onClick={() => onDownload(asset)}>
          {t('download')}
        </Button>
        <Button
          size="sm"
          variant="secondary"
          icon={<ShareIcon />}
          disabled={!asset.available || !asset.is_generated}
          title={asset.is_generated ? t('export') : t('modelAssetExportUnavailable')}
          onClick={() => onExport(asset)}
        >
          {t('export')}
        </Button>
        {canDelete ? (
          <Button
            size="sm"
            variant="secondary"
            className={styles.dangerAction}
            icon={<DeleteIcon />}
            onClick={() => onDelete(asset)}
          >
            {t('delete')}
          </Button>
        ) : (
          <Button
            size="sm"
            variant="secondary"
            icon={<DeleteIcon />}
            disabled
            title={t('modelAssetDeletePermissionRequired')}
          >
            {t('delete')}
          </Button>
        )}
      </div>

      {canGenerate && asset.available && asset.reshoot_kind ? (
        <div className={styles.reshoot}>
          <Button
            type="button"
            icon={<Camera size={16} />}
            onClick={() => openMaterials({ parent: asset })}
            variant="secondary"
            size="sm"
          >
            {t('reconstruction.reshoot')}
          </Button>
        </div>
      ) : null}
      <div className={styles.tabs} role="tablist" aria-label={t('modelAssetDetailsTabs')}>
        <button
          type="button"
          className={activeTab === 'details' ? styles.tabActive : ''}
          role="tab"
          aria-selected={activeTab === 'details'}
          onClick={() => setActiveTab('details')}
        >
          {t('modelAssetDetails')}
        </button>
        <button
          type="button"
          className={activeTab === 'metadata' ? styles.tabActive : ''}
          role="tab"
          aria-selected={activeTab === 'metadata'}
          onClick={() => setActiveTab('metadata')}
        >
          {t('modelAssetMetadata')}
        </button>
      </div>

      <div className={styles.detailBody}>
        {activeTab === 'details' ? (
          <>
            {asset.is_generated ? (
              <section className={styles.generationSummary} aria-label={t('modelAssetGenerationSummary')}>
                <h3>{t('modelAssetGenerationSummary')}</h3>
                {asset.source_generation_kind === 'edited' ? <p>{t('modelAssetGenerationInherited')}</p> : null}
                {generationFields.length ? (
                  <dl className={styles.fieldList}>
                    {generationFields.map(([label, value]) => (
                      <div key={label} className={styles.fieldRow}><dt>{label}</dt><dd data-tooltip={value}>{value}</dd></div>
                    ))}
                  </dl>
                ) : <p>{t('modelAssetNoGenerationRecord')}</p>}
                {durationFields.some(([, seconds]) => seconds != null && Number.isFinite(seconds) && seconds >= 0) ? (
                  <details className={styles.generationStages}>
                    <summary>{t('modelAssetGenerationStages')}</summary>
                    <dl className={styles.fieldList}>
                      {durationFields.map(([key, value]) => value != null && Number.isFinite(value) && value >= 0 ? (
                        <div key={key} className={styles.fieldRow}>
                          <dt>{t(key, { defaultValue: t('modelAssetGenerationOther') })}</dt>
                          <dd>{formatDuration(value)}</dd>
                        </div>
                      ) : null)}
                    </dl>
                  </details>
                ) : null}
              </section>
            ) : null}
            <dl className={styles.fieldList}>
              {fields.map(([label, value]) => (
                <div key={label} className={styles.fieldRow}>
                  <dt>{label}</dt>
                  <dd data-tooltip={value}>{value}</dd>
                </div>
              ))}
            </dl>
          </>
        ) : (
          <dl className={styles.fieldList}>
            {metadataEntries.length > 0 ? metadataEntries.map(([key, value]) => (
              <div key={key} className={styles.fieldRow}>
                <dt>{key}</dt>
                <dd data-tooltip={formatFieldValue(value, t('modelAssetUnknown'))}>
                  {formatFieldValue(value, t('modelAssetUnknown'))}
                </dd>
              </div>
            )) : (
              <div className={styles.metadataEmpty}>{t('modelAssetNoMetadata')}</div>
            )}
          </dl>
        )}
      </div>
    </aside>
  );
}
