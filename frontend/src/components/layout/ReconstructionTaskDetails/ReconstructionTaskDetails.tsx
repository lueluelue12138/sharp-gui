import { useEffect, useRef } from 'react';

import { Check, CircleAlert, CircleMinus, Clock3, LoaderCircle, ScanLine } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { Modal } from '@/components/common/Modal';
import { formatTaskDuration, isActiveTaskStatus, RECONSTRUCTION_PHASES, reconstructionCounter } from '@/utils';
import type { ReconstructionPhase, Task } from '@/types';

import styles from './ReconstructionTaskDetails.module.css';

interface Props {
  task: Task;
  onClose: () => void;
}

const STEPS = ['media', 'match', 'map', 'train', 'save'] as const;
const STEP_INDEX: Record<ReconstructionPhase, number> = {
  prepare: 0, restore: 0, views: 0, features: 1, retrieve: 1, match: 1, map: 2,
  dataset: 3, train: 3, export: 4, project: 4, spz: 4, done: STEPS.length,
};

export function ReconstructionTaskDetails({ task, onClose }: Props) {
  const { t, i18n } = useTranslation();
  const content = useRef<HTMLElement>(null);
  useEffect(() => {
    const trigger = document.activeElement;
    const dialog = content.current?.closest<HTMLElement>('[role="dialog"]');
    const closeButton = dialog?.querySelector('button');
    closeButton?.focus({ preventScroll: true });
    const keepFocus = (event: KeyboardEvent) => {
      if (event.key === 'Tab' && closeButton && dialog?.querySelectorAll('button').length === 1) {
        event.preventDefault();
        closeButton.focus();
      }
    };
    dialog?.addEventListener('keydown', keepFocus);
    return () => {
      dialog?.removeEventListener('keydown', keepFocus);
      if (trigger instanceof HTMLElement && trigger.isConnected) trigger.focus({ preventScroll: true });
    };
  }, []);
  const live = task.details?.reconstruction;
  const active = isActiveTaskStatus(task.status);
  const waiting = task.status === 'pending';
  const failed = task.status === 'failed';
  const phase = live?.phase;
  const step = phase ? STEP_INDEX[phase] : -1;
  const stopped = failed || task.status === 'cancelled';
  const overall = task.status === 'completed' ? 100 : Math.min(100, Math.max(0, task.progress ?? 0));
  const format = (n: number) => n.toLocaleString(i18n.language, { maximumFractionDigits: 2 });
  const ratio = (count: number, total?: number) => total ? `${format(count)} / ${format(total)}` : format(count);
  const counter = reconstructionCounter(live);
  const phaseLabel = phase && phase !== 'done' ? t(`reconTask.phases.${phase}`)
    : t(`taskStage.${task.stage ?? 'starting'}`, { defaultValue: t('taskStage.starting') });
  const phaseName = stopped && phase ? `${t(`taskStatus.${task.status}`)} · ${phaseLabel}`
    : waiting || !active ? t(`taskStatus.${task.status}`)
    : live?.adjusting ? t('reconTask.adjusting') : phaseLabel;
  const metrics: [string, string][] = [];
  const add = (key: string, value?: string | number | null) => {
    if (value != null) metrics.push([t(`reconTask.${key}`), typeof value === 'number' ? format(value) : value]);
  };
  if (live?.iteration != null && !(active && phase === 'train' && counter)) add('steps', ratio(live.iteration, live.iterations));
  if (live?.splats != null) add('splats', ratio(live.splats, live.max_splats));
  if (live?.steps_per_second != null && phase === 'train') add('rate', t('reconTask.rateUnit', { value: format(live.steps_per_second) }));
  if (active && phase === 'train' && live?.training_remaining_seconds != null && live.quiet_seconds < 45) {
    add('remaining', t('reconTask.estimate', { value: formatTaskDuration(live.training_remaining_seconds) }));
  }
  if (live?.registered_views != null && !(active && phase === 'map' && counter)) add('aligned', ratio(live.registered_views, live.prepared_views));
  if (task.parent_model_id && live?.registered_new != null) add('registeredNew', ratio(live.registered_new, live.new_views));
  if (live?.feature_views != null && !live.registered_views && !(active && phase === 'features' && counter)) {
    add('features', ratio(live.feature_views, live.new_views));
  }
  if (live?.matching_pairs != null) add('pairs', live.matching_pairs);
  if (live?.sfm_points != null) add('points', live.sfm_points);
  if (live?.training_width) add('resolution', `${format(live.training_width)} px`);
  if (live?.camera_count) add('cameras', live.camera_count);
  if (live?.sampling_fps) add('sampling', `${format(live.sampling_fps)} fps`);
  if (live?.source_width && live.source_height) add('dimensions', `${live.source_width} × ${live.source_height}`);
  if (live?.duration_seconds) add('duration', formatTaskDuration(live.duration_seconds));
  if (live?.solver) add('solver', live.solver === 'caspar' ? 'Caspar GPU' : 'Ceres');
  if (task.parent_model_id) add('parent', task.parent_model_id);
  if (task.source_name && (task.source_count ?? 1) === 1) add('source', task.source_name);
  if (task.started_at) add('startedAt', new Date(task.started_at * 1000).toLocaleTimeString(i18n.language));
  const warnings = task.details?.warnings ?? [];
  const attempt = phase === 'train' ? live?.training_attempt : live?.attempt;
  const statusNote = task.error_code ? t(`videoReconError.${task.error_code}`, { defaultValue: task.error ?? '' }) : task.error;

  return (
    <Modal isOpen onClose={onClose} title={t('reconTask.title')} size="lg" portal>
      <article ref={content} className={styles.content}>
        <header className={styles.heading}>
          <span className={styles.icon}><ScanLine size={22} aria-hidden="true" /></span>
          <div>
            <h4>{task.filename}</h4>
            <p>
              {[
                task.parent_model_id ? t('reconstruction.reshoot') : task.source_media_type === 'multiview'
                  ? t('reconstruction.title') : t('videoReconDialogTitle'),
                task.quality && t(`videoReconQuality.${task.quality}`),
                task.source_count && task.source_count > 1 && t('reconTask.sources', { count: task.source_count }),
                task.vram_budget && task.vram_budget !== 'auto' && t(`videoReconVram.${task.vram_budget}`),
              ].filter(Boolean).join(' · ')}
            </p>
          </div>
        </header>
        <section className={styles.summary} data-status={task.status} aria-live="polite">
          <div className={styles.line}>
            <strong>{phaseName}{attempt && attempt > 1 && active ? ` · ${t('reconTask.retry', { count: attempt })}` : ''}</strong>
            {!waiting && <span>{t('reconTask.overall')} <b>{overall}%</b></span>}
          </div>
          {!waiting && (
            <progress aria-label={t('reconTask.overall')} value={overall} max={100} />
          )}
          {live && (
            <ol className={styles.steps} aria-label={t('reconTask.workflow')}>
              {STEPS.map((key, index) => (
                <li key={key} aria-current={index === step ? 'step' : undefined} data-complete={index < step}>
                  {index < step && <Check size={12} aria-hidden="true" />}
                  {t(`reconTask.stepsShort.${key}`)}
                </li>
              ))}
            </ol>
          )}
          {waiting && <p>{task.jobs_ahead ? t('reconTask.ahead', { count: task.jobs_ahead }) : t('reconTask.waiting')}</p>}
          {active && !waiting && phase && phase !== 'done' && (
            <p>{t(`reconTask.hints.${live?.adjusting ? 'adjust' : phase}`)}</p>
          )}
          {live && (
            <div className={styles.line}>
              <span><Clock3 size={14} aria-hidden="true" />{t('reconTask.elapsed')} {formatTaskDuration(live.elapsed_seconds)}</span>
              {counter && phase && active && <span>{t(`reconTask.counters.${phase}`)} {ratio(counter.current, counter.total)}</span>}
            </div>
          )}
          {active && live && live.quiet_seconds >= 45 && (
            <p>{t('reconTask.quiet', { duration: formatTaskDuration(live.quiet_seconds) })}</p>
          )}
        </section>
        {statusNote && <p role="alert" className={styles.note}>{statusNote}</p>}
        {warnings.map((warning, index) => (
          <p key={`${warning.code}-${index}`} className={styles.note}>
            {t(`videoReconError.${warning.code}`, { defaultValue: warning.message })}
          </p>
        ))}
        {metrics.length > 0 && (
          <dl className={styles.metrics}>
            {metrics.map(([key, value]) => (
              <div key={key}><dt>{key}</dt><dd>{value}</dd></div>
            ))}
          </dl>
        )}
        {live && (
          <section className={styles.timeline}>
            <h5>{t('reconTask.timeline')}</h5>
            <ol>
              {RECONSTRUCTION_PHASES.map((key) => {
                const seconds = live.phase_seconds[key];
                if (seconds == null) return null;
                const current = phase === key;
                return (
                  <li key={key} aria-current={current ? 'step' : undefined}>
                    {current && failed ? <CircleAlert size={15} className={styles.failed} />
                      : current && stopped ? <CircleMinus size={15} className={styles.stopped} />
                      : current && active ? <LoaderCircle size={15} className={styles.spin} />
                        : <Check size={15} />}
                    <span>{t(`reconTask.phases.${key}`)}</span>
                    <time>{seconds < 1 ? t('reconTask.underSecond') : formatTaskDuration(seconds)}</time>
                  </li>
                );
              })}
            </ol>
          </section>
        )}
      </article>
    </Modal>
  );
}
