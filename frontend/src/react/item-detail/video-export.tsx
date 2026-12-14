import { useEffect, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { RiFileVideoLine } from '@remixicon/react';
import { Button } from '@/components/base/buttons/button';
import { Select, SelectItem } from '@/components/base/select/select';
import { fmtDur, fmtSize, requestErrorMessage } from '@peach/legacy/core';
import { confirmModal } from '@peach/legacy/ui';
import { apiGet, apiSend } from '../../api';
import { videoCodecLabel } from '../../core/stored-values';
import { codedText } from '../../core/server-text';
import { t } from '../../i18n';
import { FormModal } from '../components/form-modal';
import { Note } from '../components/note';
import { TaskProgress } from '../components/task-progress';
import { busyProps } from '../settings/busy-props';
import { itemKey, type DetailItem } from './item-detail';

const ENDPOINT = '/api/video-export';
const copy = (name: string, values: Record<string, string | number> = {}) => t('catalog:videoExport.' + name, values);

type Preset = 'auto' | '1080' | '2160';
interface Video {
  name: string;
  codec: string;
  width: number;
  height: number;
  duration: number;
  size: number;
  audio: number[];
  subtitles: number;
}
interface ExportTask {
  job_id: string;
  status: 'running' | 'complete' | 'failed' | 'cancelled' | 'refresh_pending' | 'replaced';
  phase?: 'probing' | 'encoding' | 'muxing' | 'replacing';
  progress?: number | null;
  fps?: number | null;
  eta?: number | null;
  source?: Video;
  output?: Video;
  replace_reason?: string | null;
  backup?: string;
  error?: string;
}
interface ExportStatus {
  available: boolean;
  can_write: boolean;
  task: ExportTask | null;
  source?: Video;
  plans?: Record<Preset, [string, number, number]>;
}

export function canExportVideo(item: Pick<DetailItem, 'vcodec' | 'medium' | 'name' | 'disposal' | 'location'>) {
  return (!item.medium || item.medium === 'video') && item.location !== 'online' && !item.disposal
    && Boolean(item.vcodec) && !/\.(?:strm|iso)$/i.test(item.name ?? '') && !/^(?:hevc|h\.?265)$/i.test(item.vcodec ?? '');
}

function specs(video: Video): string {
  return [videoCodecLabel(video.codec), `${video.width}×${video.height}`,
    fmtDur(video.duration), fmtSize(video.size), copy('audioCount', { count: video.audio.length }),
    copy('subtitleCount', { count: video.subtitles })].join(' · ');
}

export function useVideoExport(item: DetailItem, toast: (message: string) => void) {
  const client = useQueryClient();
  const id = item.id;
  const eligible = canExportVideo(item);
  const [formId, openForm] = useState<number | null>(null);
  const [preset, setPreset] = useState<Preset>('auto');
  const [replacementId, setReplacementId] = useState<number | null>(null);
  const key = ['video-export', id] as const;
  const status = useQuery({
    queryKey: key, enabled: eligible || replacementId === id,
    queryFn: ({ signal }) => apiGet<ExportStatus>(`${ENDPOINT}?id=${id}`, signal),
    refetchInterval: query => query.state.data?.task?.status === 'running' ? 1200 : false,
  });
  const inspection = useQuery({
    queryKey: ['video-export-source', id], enabled: eligible && formId === id, staleTime: 0,
    queryFn: ({ signal }) => apiGet<ExportStatus>(`${ENDPOINT}?id=${id}&inspect=1`, signal),
  });
  const task = status.data?.task;
  const operation = useMutation({
    mutationFn: async ({ action, jobId }: { action: 'cancel' | 'open' | 'replace' | 'refresh'; jobId: string }) => {
      const writing = action === 'replace' || action === 'refresh';
      const result = await apiSend<ExportStatus>(writing ? `${ENDPOINT}/replace` : ENDPOINT,
        { id, action, job_id: jobId });
      if (action !== 'open') client.setQueryData(key, result);
      if (writing) setReplacementId(id);
    },
  });
  useEffect(() => {
    if (replacementId !== id || task?.status !== 'replaced') return;
    setReplacementId(null);
    toast(copy('replaced'));
    void client.invalidateQueries({ queryKey: itemKey(id) });
    void client.invalidateQueries({ queryKey: ['catalog-grid'] });
  }, [client, id, replacementId, task?.status, toast]);

  const plan = inspection.data?.plans?.[preset];
  const source = inspection.data?.source;
  const running = task?.status === 'running';
  const button = eligible && status.data?.available ? (
    <Button size="xs" variant="secondary" iconOnly leadingIcon={RiFileVideoLine}
      data-video-export="" title={copy('title')} aria-label={copy('title')} aria-haspopup="dialog" disabled={running}
      onClick={() => { setPreset('auto'); openForm(id) }} />
  ) : null;
  const form = eligible && formId === id ? (
    <FormModal title={copy('title')} confirmLabel={copy('start')} confirmDisabled={!source || !plan || inspection.isFetching}
      onConfirm={async () => {
        const result = await apiSend<ExportStatus>(ENDPOINT, { id, action: 'start', preset });
        client.setQueryData(key, result);
      }} onClose={() => openForm(null)}>
      {inspection.isFetching ? <TaskProgress kind="radar" label={copy('probing')} /> : null}
      {inspection.error ? <Note tone="error">{requestErrorMessage(inspection.error)}</Note> : null}
      <div className="break-all">{source?.name ?? item.name}<div>{source ? specs(source) : [
        item.vcodec ? videoCodecLabel(item.vcodec) : '',
        item.width && item.height ? `${item.width}×${item.height}` : '',
        item.size ? fmtSize(item.size) : '',
      ].filter(Boolean).join(' · ')}</div></div>
      <Select aria-label={copy('resolution')} size="sm" selectedKey={preset}
        onSelectionChange={value => { if (value === 'auto' || value === '1080' || value === '2160') setPreset(value) }}>
        <SelectItem id="auto">{inspection.data?.plans
          ? copy('automatic', { preset: inspection.data.plans.auto[0] }) : copy('automaticPending')}</SelectItem>
        <SelectItem id="1080">1080p</SelectItem>
        <SelectItem id="2160">2160p (4K)</SelectItem>
      </Select>
      {plan ? <div>{copy('planned', { width: plan[1], height: plan[2] })}</div> : null}
      <div>{copy('destination')}</div>
      {source && (source.audio.some(channels => channels > 2) || source.subtitles > 0)
        ? <Note tone="warning">{copy('tracksNotice')}</Note> : null}
    </FormModal>
  ) : null;

  const change = (action: 'cancel' | 'open' | 'refresh') => {
    if (task) operation.mutate({ action, jobId: task.job_id });
  };
  const replace = () => {
    if (!task?.output || !task.source) return;
    void confirmModal({
      title: copy('replaceTitle'), danger: true, confirmLabel: copy('confirmReplace'),
      body: copy('replaceBody', { backup: `.${task.source.name}.peach-original` }),
      items: [`${task.source.name} · ${specs(task.source)}`, `${task.output.name} · ${specs(task.output)}`],
      onConfirm: () => operation.mutateAsync({ action: 'replace', jobId: task.job_id }),
    });
  };

  let receipt = null;
  if (running) {
    const phase = task.phase ?? 'probing';
    const percent = typeof task.progress === 'number' ? copy('percent', { value: Math.round(task.progress) }) : '';
    const rate = task.fps ? copy('fps', { fps: Math.round(task.fps) }) : '';
    const eta = typeof task.eta === 'number' ? copy('remaining', { duration: fmtDur(task.eta) }) : copy('estimating');
    const label = [copy(phase), percent, rate, phase === 'encoding' ? eta : ''].filter(Boolean).join(' · ');
    receipt = <div className="flex flex-col items-start gap-2">
      <div className="w-full"><TaskProgress kind={phase === 'probing' ? 'radar' : 'gather'} label={label}
        value={task.progress ?? 0} total={typeof task.progress === 'number' ? 100 : null} /></div>
      {phase !== 'replacing' ? <Button size="small" variant="secondary" onClick={() => change('cancel')}
        {...busyProps(operation.isPending)}>{copy('cancel')}</Button> : null}
    </div>;
  } else if (task?.output && task.source && (task.status === 'complete' || task.status === 'refresh_pending')) {
    const saving = Math.round((1 - task.output.size / task.source.size) * 100);
    receipt = <div className="flex min-w-0 flex-col gap-2" data-video-export-result="">
      <Note tone={task.status === 'refresh_pending' ? 'warning' : 'success'}>{task.status === 'refresh_pending' ? copy('refreshPending') : copy('complete', {
        source: fmtSize(task.source.size), output: fmtSize(task.output.size),
      })}{saving > 0 && task.status === 'complete' ? ` · ${copy('saving', { value: saving })}` : ''}</Note>
      <div className="flex flex-wrap gap-2">
        <Button size="small" variant="secondary" onClick={() => change('open')}
          {...busyProps(operation.isPending)}>{copy('showOutput')}</Button>
        {task.status === 'refresh_pending'
          ? <Button size="small" variant="secondary" onClick={() => change('refresh')}
            disabled={!status.data?.can_write} {...busyProps(operation.isPending)}>{copy('refresh')}</Button>
          : <Button size="small" variant="secondary" onClick={replace}
            disabled={Boolean(task.replace_reason)} {...busyProps(operation.isPending)}>{copy('replace')}</Button>}
      </div>
      {task.replace_reason && task.status === 'complete' ? <Note tone="neutral">{copy(`blocked.${task.replace_reason}`)}</Note> : null}
    </div>;
  } else if (task?.status === 'cancelled') {
    receipt = <Note tone="neutral">{copy('cancelled')}</Note>;
  }
  const failure = operation.error ? requestErrorMessage(operation.error) : codedText(task, 'error');
  return { button, form, receipt: failure ? <>{receipt}<Note tone="error">{failure}</Note></> : receipt };
}
