import { useCallback, useEffect, useRef, useState } from 'react';

const methods = { bilinear: 'Bilinear', bicubic: 'Bicúbica', fsrcnn: 'FSRCNN 2×', espcn: 'ESPCN 2×' };
const frameMethods = { original: 'Original', lanczos: 'Lanczos 2×', fsrcnn: 'FSRCNN 2×' };
const regions = { eyes: 'Olhos', face: 'Rosto', all: 'Olhos e rosto' };
type FrameMethod = keyof typeof frameMethods;
type CropMethod = keyof typeof methods;
type CropRegion = keyof typeof regions;

type Run = {
  id: string;
  kind: string;
  status: string;
  error: string | null;
  demonstration_available: boolean;
  progress: { frames_processed: number; stage: string } | null;
  config: { frame_upscale?: FrameMethod; super_resolution?: { method: CropMethod; region: CropRegion } };
};
type DemonstrationStatus = { latest: Run | null; available: Run | null };
const stages: Record<string, string> = {
  inference: 'Estimando o olhar', evaluation: 'Calibrando a sessão', rendering: 'Montando o MP4',
};

async function request<T>(url: string, init?: RequestInit): Promise<T> {
  const response = await fetch(url, init);
  const value = await response.json();
  if (!response.ok) throw new Error(typeof value.detail === 'string' ? value.detail : 'Não foi possível concluir a solicitação.');
  return value as T;
}

export default function Demonstration({ sessionId }: { sessionId: string }) {
  const [run, setRun] = useState<Run | null>(null);
  const [available, setAvailable] = useState<Run | null>(null);
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [frameMethod, setFrameMethod] = useState<FrameMethod>('original');
  const [method, setMethod] = useState<CropMethod>('bilinear');
  const [region, setRegion] = useState<CropRegion>('eyes');
  const sequence = useRef(0);
  const active = run?.status === 'queued' || run?.status === 'running';
  const disabled = loading || busy || active;
  const rendered = available?.config.super_resolution;

  const refresh = useCallback(async (signal?: AbortSignal) => {
    const ticket = ++sequence.current;
    try {
      const value = await request<DemonstrationStatus>(`/api/sessions/${sessionId}/demonstration`, { signal });
      if (ticket === sequence.current && !signal?.aborted) {
        setRun(value.latest);
        setAvailable(value.available);
        setError('');
      }
    } catch (e) {
      if (ticket === sequence.current && !signal?.aborted) setError(e instanceof Error ? e.message : String(e));
    } finally {
      if (ticket === sequence.current && !signal?.aborted) setLoading(false);
    }
  }, [sessionId]);

  useEffect(() => {
    const controller = new AbortController();
    void refresh(controller.signal);
    return () => { controller.abort(); sequence.current += 1; };
  }, [refresh]);

  useEffect(() => {
    if (!active) return;
    const controller = new AbortController();
    const timer = window.setInterval(() => { void refresh(controller.signal); }, 2000);
    return () => { window.clearInterval(timer); controller.abort(); };
  }, [active, refresh]);

  async function generate() {
    if (busy || active) return;
    sequence.current += 1;
    setBusy(true); setError('');
    try {
      const value = await request<Run>(`/api/sessions/${sessionId}/demonstration`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ frame_upscale: frameMethod, method, region }),
      });
      setRun(value);
    } catch (e) {
      // Refresh an attempt that may have been accepted before a connection failure.
      await refresh();
      setError(e instanceof Error ? e.message : String(e));
    } finally { setBusy(false); }
  }

  return <section className="demonstration" aria-label="Demonstração em MP4">
    <div className="crop-settings">
      <label>Quadro selfie antes da detecção
        <select value={frameMethod} disabled={disabled} onChange={event => setFrameMethod(event.target.value as FrameMethod)}>
          {Object.entries(frameMethods).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
        </select>
      </label>
      <label>Método para os recortes
        <select value={method} disabled={disabled} onChange={event => setMethod(event.target.value as CropMethod)}>
          {Object.entries(methods).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
        </select>
      </label>
      {method !== 'bilinear' && <label>Aplicar a
        <select value={region} disabled={disabled} onChange={event => setRegion(event.target.value as CropRegion)}>
          {Object.entries(regions).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
        </select>
      </label>}
    </div>
    <div className="experiment-actions">
      <button type="button" className="refresh-button primary-button" disabled={disabled}
        onClick={() => void generate()}>
        {busy ? 'Preparando…' : active ? 'Gerando demonstração…' : available ? 'Gerar novamente' : 'Gerar demonstração em MP4'}
      </button>
      {available && <a className="refresh-button" href={`/api/runs/${available.id}/demonstration?download=true`}>Baixar MP4</a>}
      {error && !active && <button className="refresh-button" onClick={() => void refresh()}>Atualizar</button>}
    </div>
    {active && <p role="status" aria-live="polite">{run.status === 'queued' ? 'Na fila para processamento.' :
      `${stages[run.progress?.stage ?? ''] ?? 'Processando a coleta'}${run.progress ? ` · ${run.progress.frames_processed} quadros` : ''}.`}
      {' '}Você pode sair desta página e voltar depois.</p>}
    {error && <p role="alert" className="experiment-error">{error}</p>}
    {run?.status === 'failed' && <p role="alert" className="experiment-error">Não foi possível gerar o MP4. {run.error} Você pode tentar novamente.</p>}
    {available && <>
      <video className="demonstration-video" key={available.id} controls preload="metadata" src={`/api/runs/${available.id}/demonstration`} />
      <p>Quadro selfie {frameMethods[available.config.frame_upscale ?? 'original']} · Recortes {methods[rendered?.method ?? 'bilinear']}
        {rendered && rendered.method !== 'bilinear' ? ` · ${regions[rendered.region]}` : ''}.</p>
    </>}
  </section>;
}
