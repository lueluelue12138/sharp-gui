import { useEffect, useMemo, useState } from 'react';

import { CircleHelp } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { useShallow } from 'zustand/react/shallow';

import { selectCanGenerateModels, useAppStore } from '@/store';

import {
  ApiError,
  createMaterialReconstruction,
  createVideoReconstruction,
  createVideoReconstructionFromFile,
  fetchVideoReconstructionStatus,
} from '@/api';
import { Button } from '@/components/common/Button';
import { ChevronDownIcon, SparklesIcon } from '@/components/common/Icons';
import { Modal } from '@/components/common/Modal';
import { ReconstructionMaterials } from '@/components/photoGallery/ReconstructionMaterials';
import { addMaterialFiles, materialSummary } from '@/utils/reconstructionMaterials';

import type {
  PhotoItem,
  ReconstructionCameraRelation,
  ReconstructionImageOrder,
  ReconstructionSelection,
  VideoReconstructionCustomOptions,
  VideoReconstructionEngine,
  VideoReconstructionMatchingMethod,
  VideoReconstructionMode,
  VideoReconstructionQuality,
} from '@/types';

import styles from './VideoReconstructionDialog.module.css';

const MAX_OUTPUT_NAME_LENGTH = 120;

const MODE_OPTIONS: VideoReconstructionMode[] = ['auto', 'object', 'environment'];
const QUALITY_OPTIONS: VideoReconstructionQuality[] = ['preview', 'high', 'extreme', 'custom'];
const MATCHING_OPTIONS: VideoReconstructionMatchingMethod[] = ['sequential', 'exhaustive'];
const DEFAULT_CUSTOM_OPTIONS: Required<VideoReconstructionCustomOptions> = {
  frame_count: 600,
  max_num_iterations: 15000,
  max_resolution: 1920,
  matching_method: 'sequential',
};

function deriveOutputName(filename: string): string {
  const withoutExtension = filename.replace(/\.[^.]+$/, '');
  return Array.from(withoutExtension)
    .map((char) => (char.charCodeAt(0) < 32 || '<>:"/\\|?*'.includes(char) ? '_' : char))
    .join('')
    .trim()
    .slice(0, MAX_OUTPUT_NAME_LENGTH);
}

export function VideoReconstructionDialog() {
  const { t } = useTranslation();
  const canGenerate = useAppStore(selectCanGenerateModels);
  const {
    isOpen,
    target,
    fileTarget,
    selection,
    dependencies,
    config,
    submitting,
    closeDialog,
    openGuide,
    setStatus,
    setSubmitting,
    upsertTasks,
  } = useAppStore(
    useShallow((state) => ({
      isOpen: state.videoReconstructionDialogOpen,
      target: state.videoReconstructionTarget,
      fileTarget: state.videoReconstructionFileTarget,
      selection: state.reconstructionSelection,
      dependencies: state.videoReconstructionDependencies,
      config: state.videoReconstructionConfig,
      submitting: state.videoReconstructionSubmitting,
      closeDialog: state.closeVideoReconstructionDialog,
      openGuide: state.openVideoReconstructionGuide,
      setStatus: state.setVideoReconstructionStatus,
      setSubmitting: state.setVideoReconstructionSubmitting,
      upsertTasks: state.upsertTasks,
    })),
  );
  const [mode, setMode] = useState<VideoReconstructionMode>('auto');
  const [quality, setQuality] = useState<VideoReconstructionQuality>('extreme');
  const [items, setItems] = useState<PhotoItem[]>([]);
  const [files, setFiles] = useState<File[]>([]);
  const [parent, setParent] = useState<ReconstructionSelection['parent']>();
  const [order, setOrder] = useState<ReconstructionImageOrder>('auto');
  const [relation, setRelation] = useState<ReconstructionCameraRelation>('auto');
  const [retainProject, setRetainProject] = useState(true);
  const summary = materialSummary(items, files, Boolean(parent));
  const engine: VideoReconstructionEngine = 'brush';
  const [customOptions, setCustomOptions] = useState<Required<VideoReconstructionCustomOptions>>(DEFAULT_CUSTOM_OPTIONS);
  const [outputName, setOutputName] = useState('');
  const [keepIntermediateFiles, setKeepIntermediateFiles] = useState(false);
  const [advancedOpen, setAdvancedOpen] = useState(false);
  const [message, setMessage] = useState<{ tone: 'error' | 'success' | 'warning'; text: string } | null>(null);
  const [statusLoading, setStatusLoading] = useState(false);
  const [uploadProgress, setUploadProgress] = useState<number | null>(null);

  useEffect(() => {
    if (!isOpen) {
      setFiles([]);
      setItems([]);
      setParent(undefined);
      return;
    }
    const targetName = selection?.parent ? `${selection.parent.name}-${t('reconstruction.suffix')}`
      : target?.name ?? fileTarget?.name ?? selection?.items?.[0]?.name ?? selection?.files?.[0]?.name
        ?? t('reconstruction.defaultName');
    setItems(selection?.items ?? []);
    setFiles(addMaterialFiles([], selection?.files ?? []).files);
    setParent(selection?.parent);
    setOrder('auto');
    setRelation('auto');
    setRetainProject(true);
    setMode('auto');
    setQuality(selection ? 'extreme' : config.default_quality);
    setCustomOptions({
      ...DEFAULT_CUSTOM_OPTIONS,
      max_num_iterations: 15000,
    });
    setOutputName(deriveOutputName(targetName));
    setKeepIntermediateFiles(config.keep_intermediate_files);
    setAdvancedOpen(false);
    setMessage(null);
    setUploadProgress(null);
  }, [config.default_quality, config.keep_intermediate_files, fileTarget, isOpen, selection, t, target]);

  useEffect(() => {
    if (!isOpen) {
      return;
    }
    if (dependencies && !dependencies.summary.checking) {
      setStatusLoading(false);
      return;
    }

    let cancelled = false;
    let retryTimer: number | undefined;
    const loadStatus = () => {
      setStatusLoading(true);
      void fetchVideoReconstructionStatus()
        .then((status) => {
          if (!cancelled) {
            setStatus(status.dependencies, status.config);
          }
        })
        .catch((error: unknown) => {
          if (!cancelled) {
            const text = error instanceof Error ? error.message : t('videoReconStatusLoadFailed');
            setMessage({ tone: 'error', text });
          }
        })
        .finally(() => {
          if (!cancelled) {
            setStatusLoading(false);
          }
        });
    };

    if (dependencies?.summary.checking) {
      retryTimer = window.setTimeout(loadStatus, 1400);
    } else {
      loadStatus();
    }

    return () => {
      cancelled = true;
      if (retryTimer !== undefined) {
        window.clearTimeout(retryTimer);
      }
    };
  }, [dependencies, isOpen, setStatus, t]);

  const customValidationMessage = useMemo(() => {
    if (quality !== 'custom') {
      return null;
    }
    if (customOptions.frame_count < 24 || customOptions.frame_count > 1200) {
      return t('videoReconCustomValidation.frameCount');
    }
    if (customOptions.max_num_iterations < 1000 || customOptions.max_num_iterations > 80000) {
      return t('videoReconCustomValidation.iterations');
    }
    if ((!Number.isInteger(customOptions.max_resolution)
      || customOptions.max_resolution < 640 || customOptions.max_resolution > 3840)) {
      return t('videoReconCustomValidation.maxResolution');
    }
    if (customOptions.matching_method === 'exhaustive' && customOptions.frame_count > 450) {
      return t('videoReconCustomValidation.exhaustiveFrames');
    }
    return null;
  }, [customOptions, quality, t]);

  const supportsNative = dependencies?.brush.tools.some((tool) => tool.name === 'brush' && tool.native_camera);
  const engineAvailable = Boolean(dependencies?.summary.brush_available && (!selection || supportsNative));
  const dependenciesChecking = Boolean(dependencies?.summary.checking) || statusLoading;
  const canSubmit = (selection ? summary.ready : target?.media_type === 'video' || Boolean(fileTarget))
    && canGenerate
    && !submitting
    && !dependenciesChecking
    && engineAvailable
    && !customValidationMessage
    && outputName.trim().length > 0
    && outputName.trim().length <= MAX_OUTPUT_NAME_LENGTH;

  const dependencyMessage = useMemo(() => {
    if (!canGenerate) return t('ownerOnlyAction');
    if (dependencies?.summary.checking) {
      return t('videoReconCheckingDependencies');
    }
    if (!dependencies) {
      return statusLoading ? t('videoReconCheckingDependencies') : null;
    }
    if (!dependencies.required.available) {
      return t('videoReconRequiredMissing');
    }
    const tools = dependencies.brush.tools;
    if (tools.some((tool) => tool.name === 'colmap' && !tool.available)) {
      return t('videoReconColmapMissing');
    }
    if (!engineAvailable) {
      return t('videoReconBrushMissing');
    }
    return t('videoReconDependenciesReady', { engine: t(`videoReconEngine.${engine}`) });
  }, [canGenerate, dependencies, engine, engineAvailable, statusLoading, t]);

  const handleSubmit = async () => {
    if (!canSubmit) {
      return;
    }

    setSubmitting(true);
    setMessage(null);
    setUploadProgress(fileTarget || files.length ? 0 : null);
    try {
      const requestOptions = {
        mode,
        quality,
        custom_options: quality === 'custom' ? {
          frame_count: customOptions.frame_count,
          max_num_iterations: customOptions.max_num_iterations,
          matching_method: customOptions.matching_method,
          max_resolution: customOptions.max_resolution,
        } : undefined,
        engine,
        output_name: outputName.trim(),
        keep_intermediate_files: keepIntermediateFiles,
        retain_project: retainProject,
      };
      const response = selection
        ? await createMaterialReconstruction({
            ...requestOptions,
            files,
            media_ids: items.map((item) => item.id),
            parent_model_id: parent?.id,
            image_order: summary.photos > 450 && order === 'exhaustive' ? 'auto' : order,
            camera_relation: relation,
          }, ({ percent }) => setUploadProgress(percent))
        : fileTarget
        ? await createVideoReconstructionFromFile(fileTarget, requestOptions, {
            onUploadProgress: ({ percent }) => setUploadProgress(percent),
          })
        : await createVideoReconstruction({
            video_id: target!.id,
            ...requestOptions,
          });
      if (response.task) {
        upsertTasks([response.task]);
      }
      setMessage({ tone: 'success', text: t('videoReconQueued') });
      window.setTimeout(() => closeDialog(), 260);
    } catch (error) {
      setUploadProgress(null);
      const text = error instanceof ApiError && error.data?.code
        ? t(`videoReconError.${error.data.code}`, { defaultValue: error.message })
        : error instanceof Error
          ? error.message
          : t('videoReconCreateFailed');
      setMessage({ tone: 'error', text });
    } finally {
      setSubmitting(false);
    }
  };

  const updateCustomOption = <Key extends keyof VideoReconstructionCustomOptions>(
    key: Key,
    value: Required<VideoReconstructionCustomOptions>[Key],
  ) => {
    setCustomOptions((current) => ({ ...current, [key]: value }));
  };

  const updateCustomNumber = (
    key: 'frame_count' | 'max_num_iterations' | 'max_resolution',
    value: string,
  ) => {
    const parsed = Number.parseInt(value, 10);
    updateCustomOption(key, Number.isFinite(parsed) ? parsed : 0);
  };

  return (
    <Modal
      isOpen={isOpen}
      onClose={submitting ? () => undefined : closeDialog}
      title={t(selection ? parent ? 'reconstruction.reshoot' : 'reconstruction.title' : 'videoReconDialogTitle')}
      size="lg"
      portal
    >
      <div className={styles.root}>
        {selection ? (
          <ReconstructionMaterials
            items={items}
            files={files}
            parent={parent}
            imageOrder={order}
            cameraRelation={relation}
            disabled={submitting}
            onItems={setItems}
            onFiles={(incoming) => {
              if (!summary.total && incoming.length && outputName === t('reconstruction.defaultName')) {
                setOutputName(deriveOutputName(incoming[0].name));
              }
              setFiles(incoming);
              if (order === 'exhaustive' && materialSummary(items, incoming, Boolean(parent)).photos > 450) setOrder('auto');
            }}
            onParent={(next) => {
              setParent(next);
              setRelation('auto');
              setOutputName(next ? `${next.name.slice(0, 100)}-${t('reconstruction.suffix')}`
                : deriveOutputName(items[0]?.name ?? files[0]?.name ?? t('reconstruction.defaultName')));
            }}
            onOrder={setOrder}
            onRelation={setRelation}
          />
        ) : (
        <div className={styles.summary}>
          <SparklesIcon width={18} height={18} />
          <div>
            <strong>{target?.name ?? fileTarget?.name ?? t('photoVideo')}</strong>
            <span>{dependencyMessage}</span>
          </div>
        </div>
        )}

        {!selection && <fieldset className={styles.fieldset} disabled={submitting}>
          <label className={styles.label}>{t('videoReconModeLabel')}</label>
          <div className={styles.segmented}>
            {MODE_OPTIONS.map((option) => (
              <button
                key={option}
                className={[styles.segmentBtn, mode === option ? styles.segmentActive : ''].filter(Boolean).join(' ')}
                onClick={() => setMode(option)}
                type="button"
              >
                <span>{t(`videoReconMode.${option}`)}</span>
                <small>{t(`videoReconModeMeta.${option}`)}</small>
              </button>
            ))}
          </div>
          <p className={styles.parameterHint}>{t(`videoReconModeHint.${mode}`)}</p>
        </fieldset>}

        <fieldset className={styles.fieldset} disabled={submitting}>
          <label className={styles.label}>{t('videoReconQualityLabel')}</label>
          <div className={`${styles.segmented} ${styles.qualityOptions}`}>
            {QUALITY_OPTIONS.map((option) => (
              <button
                key={option}
                className={[styles.segmentBtn, quality === option ? styles.segmentActive : ''].filter(Boolean).join(' ')}
                onClick={() => setQuality(option)}
                type="button"
              >
                <span>{t(`videoReconQuality.${option}`)}</span>
                <small>
                  {(selection ? 'extreme' : config.default_quality) === option
                    ? `${t('videoReconRecommended')} / ${t(`videoReconQualityMetaByEngine.${engine}.${option}`)}`
                    : t(`videoReconQualityMetaByEngine.${engine}.${option}`)}
                </small>
              </button>
            ))}
          </div>
          <p className={styles.parameterHint}>{t(`videoReconQualityHintByEngine.${engine}.${quality}`)}</p>
        </fieldset>

        {quality === 'custom' ? (
          <div className={styles.customPanel}>
            <div className={styles.customHeader}>
              <strong>{t('videoReconCustomTitle')}</strong>
              <span>{t('videoReconCustomHint')}</span>
            </div>

            <div className={styles.customGrid}>
              {(!selection || summary.videos > 0) && <label className={styles.numberField}>
                <span>{t('videoReconCustomFrameCount')}</span>
                <input
                  className={styles.numberInput}
                  type="number"
                  min={24}
                  max={1200}
                  step={12}
                  value={customOptions.frame_count}
                  disabled={submitting}
                  onChange={(event) => updateCustomNumber('frame_count', event.target.value)}
                />
                <small>{t('videoReconCustomFrameCountHint')}</small>
              </label>}

              <label className={styles.numberField}>
                <span>{t('videoReconCustomIterations')}</span>
                <input
                  className={styles.numberInput}
                  type="number"
                  min={1000}
                  max={80000}
                  step={1000}
                  value={customOptions.max_num_iterations}
                  disabled={submitting}
                  onChange={(event) => updateCustomNumber('max_num_iterations', event.target.value)}
                />
                <small>{t('videoReconCustomIterationsHint')}</small>
              </label>
            </div>

              <label className={styles.numberField}>
                <span>{t('videoReconCustomMaxResolution')}</span>
                <input
                  className={styles.numberInput}
                  type="number"
                  min={640}
                  max={3840}
                  step={80}
                  value={customOptions.max_resolution}
                  disabled={submitting}
                  onChange={(event) => updateCustomNumber('max_resolution', event.target.value)}
                />
                <small>{t('videoReconCustomMaxResolutionHint')}</small>
              </label>

            {(!selection || summary.videos > 0) && <fieldset className={styles.fieldset} disabled={submitting}>
              <label className={styles.label}>{t('videoReconCustomMatching')}</label>
              <div className={styles.segmented}>
                {MATCHING_OPTIONS.map((option) => (
                  <button
                    key={option}
                    className={[
                      styles.segmentBtn,
                      customOptions.matching_method === option ? styles.segmentActive : '',
                    ].filter(Boolean).join(' ')}
                    onClick={() => updateCustomOption('matching_method', option)}
                    type="button"
                  >
                    <span>{t(`videoReconMatching.${option}`)}</span>
                    <small>{t(`videoReconMatchingMeta.${option}`)}</small>
                  </button>
                ))}
              </div>
              <p className={styles.parameterHint}>{t('videoReconCustomMatchingHint')}</p>
            </fieldset>}


            {customValidationMessage ? (
              <div className={[styles.message, styles.warning].join(' ')}>
                {customValidationMessage}
              </div>
            ) : null}
          </div>
        ) : null}

        <div className={styles.fieldset}>
          <label className={styles.label} htmlFor="video-recon-output-name">
            {t('videoReconOutputName')}
          </label>
          <input
            id="video-recon-output-name"
            className={styles.input}
            value={outputName}
            maxLength={MAX_OUTPUT_NAME_LENGTH}
            disabled={submitting}
            onChange={(event) => setOutputName(event.target.value)}
            placeholder={t('videoReconOutputPlaceholder')}
          />
        </div>

        {supportsNative && (
          <label className={styles.toggleRow}>
            <span>
              <strong>{t('reconstruction.retain')}</strong>
              <small>{t('reconstruction.retainHint')}</small>
            </span>
            <input
              type="checkbox"
              checked={retainProject}
              disabled={submitting}
              onChange={(event) => setRetainProject(event.target.checked)}
            />
          </label>
        )}
        <button
          className={styles.advancedToggle}
          type="button"
          onClick={() => setAdvancedOpen((current) => !current)}
          aria-expanded={advancedOpen}
        >
          <span>{t('videoReconAdvanced')}</span>
          <ChevronDownIcon
            width={15}
            height={15}
            className={advancedOpen ? styles.advancedChevronOpen : ''}
          />
        </button>

        {advancedOpen ? (
          <div className={styles.advancedPanel}>
            <label className={styles.toggleRow}>
              <span>
                <strong>{t('videoReconKeepIntermediate')}</strong>
                <small>{t('videoReconKeepIntermediateHint')}</small>
              </span>
              <input
                type="checkbox"
                checked={keepIntermediateFiles}
                disabled={submitting}
                onChange={(event) => setKeepIntermediateFiles(event.target.checked)}
              />
            </label>

            <div className={styles.budgetHint}>
              <span>{t('videoReconVramBudget')}</span>
              <strong>{t(`videoReconVram.${config.vram_budget}`)}</strong>
            </div>
          </div>
        ) : null}

        {submitting && uploadProgress !== null ? (
          <div className={[styles.message, styles.uploading].join(' ')} role="status" aria-live="polite">
            <div className={styles.uploadProgressHeader}>
              <span>{t('videoReconUploadingFile')}</span>
              <strong>{Math.round(uploadProgress)}%</strong>
            </div>
            <div className={styles.uploadProgressBar}>
              <div
                className={styles.uploadProgressFill}
                style={{ width: `${Math.min(100, Math.max(0, uploadProgress))}%` }}
              />
            </div>
          </div>
        ) : message ? (
          <div className={[styles.message, styles[message.tone]].join(' ')} role="status" aria-live="polite">
            {message.text}
          </div>
        ) : dependencyMessage && (!engineAvailable || dependenciesChecking || !canGenerate) ? (
          <div className={[styles.message, dependenciesChecking ? styles.warning : engineAvailable ? styles.success : styles.error].join(' ')}>
            {dependencyMessage}
          </div>
        ) : null}

        <div className={styles.actions}>
          <Button
            variant="ghost"
            type="button"
            onClick={openGuide}
            icon={<CircleHelp width={16} height={16} />}
          >
            {t('videoReconOpenGuide')}
          </Button>
          <div className={styles.actionGroup}>
            <Button variant="secondary" type="button" onClick={closeDialog} disabled={submitting}>
              {t('cancel')}
            </Button>
            <Button
              variant="primary"
              type="button"
              onClick={handleSubmit}
              disabled={!canSubmit}
              icon={<SparklesIcon width={16} height={16} />}
            >
              {submitting ? t('videoReconSubmitting') : t(selection ? 'reconstruction.start' : 'videoReconStart')}
            </Button>
          </div>
        </div>
      </div>
    </Modal>
  );
}
