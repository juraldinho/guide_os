import { useEffect, useRef, useState } from 'react';
import { ApiError, type GoogleConnectionClient, type GoogleCandidate, type GoogleCandidateDetail,
  type GoogleCandidateDraft, type GoogleCandidateEdit, type GoogleConfirmation, type GoogleBatchItem, type GoogleBatchOutcome } from '@/api/httpClient';

interface Props {
  client: GoogleConnectionClient; account: string; generation: number;
  canLoad: boolean; onRefresh: () => Promise<void>; onLoadResult: (message: string) => void;
}
const errorText = (error: unknown) => error instanceof ApiError && error.status === 400
  ? 'Проверьте название, даты, время и ставку. Исправленный интервал нужно отметить просмотренным.'
  : error instanceof ApiError && error.code === 'recovery_required' ? 'Подключение заблокировано. Восстановление недоступно.'
  : error instanceof ApiError && error.code === 'reauthorization_required' ? 'Разрешение Google недействительно. Подключите Google заново.'
  : error instanceof ApiError && error.code === 'candidate_stale' ? 'Черновик изменился или подключение устарело. Обновите список.'
  : 'Черновики недоступны. Проверьте подключение и повторите.';

type BatchRow = { item: GoogleBatchItem; label: string; dates: string; rate: string | null; total: string | null; defaults: string; outcome?: GoogleBatchOutcome };
const batchMessage = (result?: GoogleBatchOutcome) => !result ? 'Готов к подтверждению: сохранённые данные просмотрены' : ({
  created:'Тур создан', conflict:'Нужно подтвердить занятую дату', blocked:'Создание заблокировано',
  review_required:'Календарь изменился. Нужен новый просмотр', stale:'Черновик или подключение устарели. Нужен новый просмотр',
  invalid:'Проверьте поля и явно укажите ставку', unavailable:'Подключение недоступно',
  recovery_required:'Подключение заблокировано', reauthorization_required:'Подключите Google заново',
  unknown:'Результат неизвестен. Повторите прежний запрос'
}[result.status]);
const eligible = (item: GoogleCandidate) => item.state === 'candidate' && item.dailyRate !== null && item.sourceChanged === false && !item.requiresCorrection;

export function GoogleCalendarCandidates({client, account, generation, canLoad, onRefresh, onLoadResult}: Props) {
  const [items, setItems] = useState<GoogleCandidate[]>([]);
  const [detail, setDetail] = useState<GoogleCandidateDetail>();
  const [cursor, setCursor] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [unavailable, setUnavailable] = useState(false);
  const [notice, setNotice] = useState('');
  const [ignore, setIgnore] = useState(false);
  const [review, setReview] = useState<GoogleConfirmation>();
  const [warning, setWarning] = useState('');
  const [created, setCreated] = useState(false);
  const [selected, setSelected] = useState<string[]>([]);
  const [batch, setBatch] = useState<BatchRow[]>([]);
  const batchStorage = `google-confirm-batch:${account}`;
  const persistBatch = (rows: BatchRow[]) => {
    setBatch(rows);
    if (rows.length) sessionStorage.setItem(batchStorage,JSON.stringify(rows));
    else sessionStorage.removeItem(batchStorage);
  };
  useEffect(() => {
    setSelected([]);
    try {
      const saved = JSON.parse(sessionStorage.getItem(batchStorage) ?? '[]') as BatchRow[];
      if (Array.isArray(saved) && saved.length <= 20 && saved.every(r => r.item && typeof r.item.id === 'string' && r.item.confirmation))
        setBatch(saved);
    } catch { setBatch([]); }
  }, [batchStorage, generation]);
  const submitBatch = () => void request(async current => {
    const pending = batch.filter(r => !r.outcome || ['unknown','unavailable'].includes(r.outcome.status));
    if (!pending.length) return;
    const uncertain = batch.map(r => pending.includes(r) ? {...r,outcome:{status:'unknown'} as GoogleBatchOutcome} : r);
    persistBatch(uncertain);
    setNotice('Создание выбранных туров… Каждый результат будет показан отдельно.');
    const result = await client.confirmBatch(account,pending.map(r=>r.item));
    if (!current()) return;
    const updated = uncertain.map(row => {
      const response = result.items.find(r=>r.id===row.item.id);
      return response ? {...row,outcome:response.result} : row;
    });
    persistBatch(updated);
    const successes = updated.filter(r=>r.outcome?.status==='created').map(r=>r.item.id);
    setItems(old=>old.filter(r=>!successes.includes(r.id)));
    if (successes.length) setCreated(true);
    setNotice('Обработка завершена. Проверьте результат каждого черновика.');
  },true);
  const sequence = useRef(0);
  const working = useRef(false);
  const refreshRef = useRef(onRefresh); refreshRef.current = onRefresh;
  async function request(task: (current: () => boolean) => Promise<void>, retainConfirmation = false) {
    if (working.current) return;
    const id = ++sequence.current; working.current = true; setBusy(true); setError('');
    try { await task(() => id === sequence.current); }
    catch (e) { if (id === sequence.current) {
      setError(errorText(e));
      if (retainConfirmation && (!(e instanceof ApiError) || e.status === 0 || e.status >= 500)) return;
      if (e instanceof ApiError && e.status !== 400 && !(e.status === 502 || e.code === 'provider_unavailable')) setUnavailable(true);
      if (!(e instanceof ApiError && e.status === 400)) { setItems([]); setDetail(undefined); setCursor(null); }
    } } finally { if (id === sequence.current) { working.current = false; setBusy(false); } }
  }
  useEffect(() => {
    const id = ++sequence.current;
    working.current = true; setBusy(true); setError(''); setItems([]); setDetail(undefined); setIgnore(false); setReview(undefined); setWarning('');
    client.candidates(account, generation).then(data => {
      if (id === sequence.current) { setItems(data.candidates); setCursor(data.nextCursor); }
    }).catch(e => { if (id === sequence.current) setError(errorText(e)); })
      .finally(() => { if (id === sequence.current) { working.current = false; setBusy(false); } });
    return () => { sequence.current++; working.current = false; };
  }, [client, account, generation]);
  const open = (id: string) => void request(async current => {
    const next = await client.candidate(account, id, generation);
    if (current()) { setDetail(next); setNotice(''); setIgnore(false); setReview(undefined); setWarning(''); }
  });
  const save = (edit: GoogleCandidateEdit) => void request(async current => {
    if (!detail) return;
    const updated = await client.saveCandidate(account, detail.id, edit);
    if (current()) { setDetail(updated); setItems(old => old.map(c => c.id === updated.id ? updated : c));
      setReview(undefined); setWarning(''); setNotice('Черновик сохранён. Тур не создан.'); }
  });
  return <section aria-label="Черновики Google Calendar" style={{display:'grid',gap:12}}>
    <h3>Черновики Google Calendar</h3>
    {busy && <p role="status">Обработка черновиков…</p>}
    <p>Это заготовки, а не туры. Они не занимают даты и не участвуют в доходах или напоминаниях.</p>
    <button type="button" className="btn btn-primary" disabled={busy || !canLoad || !!detail || unavailable || !!batch.length} style={{opacity: busy || !canLoad || !!detail || unavailable ? 0.5 : 1}} onClick={() => void request(async current => {
      const result = await client.load(account, generation);
      if (!current()) return;
      if (result.calendars.some(c => c.error === 'reauthorization_required')) throw new ApiError('reauthorization_required', '', 409);
      const count = result.calendars.reduce((n,c) => n + (c.candidates ?? 0), 0);
      onLoadResult(result.status === 'failed' ? 'Загрузка не выполнена. Повторите загрузку.' :
        result.status === 'partial' ? 'Часть календарей не загрузилась. Успешные черновики сохранены; повторите загрузку.' :
        count ? `Загрузка завершена. Обработано черновиков: ${count}.` : 'Загрузка завершена. Новых черновиков нет.');
      await refreshRef.current();
    })}>{busy ? 'Загрузка…' : 'Загрузить события'}</button>
    {!canLoad && <p>Сначала явно выберите календари и сохраните выбор.</p>}
    <p>Окно: с сегодняшнего дня на 12 календарных месяцев, Asia/Tashkent. Полные даты уже начавшихся событий сохраняются.</p>
    {error && <p role="alert">{error}</p>}{notice && <p role="status">{notice}</p>}
    {created && <button type="button" className="btn btn-primary" onClick={() => window.location.reload()}>Открыть обновлённый календарь</button>}
    <button type="button" className="btn btn-secondary" disabled={busy} onClick={() => void refreshRef.current()}>Обновить черновики</button>
    {!detail && !busy && !error && !items.length && <p>Черновиков пока нет. Нажмите «Загрузить события».</p>}
    {!detail && !batch.length && <button type="button" className="btn btn-primary" disabled={busy || !selected.length} onClick={() => void request(async current => {
      const rows: BatchRow[] = [];
      for (const id of selected) {
        const saved = await client.candidate(account,id,generation);
        if (!current()) return;
        rows.push({item:{id,confirmation:{generation,version:saved.version,requestId:crypto.randomUUID(),conflictToken:null}},
          label:saved.title ?? id,dates:`${saved.startDate} — ${saved.endDate} · ${saved.draft?.startTime ? `${saved.draft.startTime}–${saved.draft.endTime} каждый день` : 'Весь день'}`,rate:saved.dailyRate,total:saved.estimatedTotal,
          defaults:`${saved.draft?.status === 'confirmed' ? 'Подтверждён' : 'Бронь'} · ${saved.draft?.paymentStatus === 'paid' ? 'Оплачен' : 'Не оплачен'}`,
          ...(!eligible(saved) ? {outcome:{status:'stale'} as GoogleBatchOutcome} : {})});
      }
      persistBatch(rows);
    })}>Проверить выбранные ({selected.length})</button>}
    {!!batch.length && <div role="dialog" aria-label="Подтвердить выбранные черновики" style={{display:'grid',gap:12}}>
      <h4>Проверьте каждый сохранённый черновик</h4>
      <p>Создаются только явно выбранные туры. Успешные результаты сохраняются, даже если другие элементы не созданы.</p>
      {batch.map(row=><div key={row.item.id} style={{padding:12,border:'1px solid var(--color-border)'}}>
        <p>{row.label} · {row.dates}</p><p>Ставка за день: {row.rate ?? 'не указана'} USD · Оценка за все дни: {row.total ?? 'недоступна'} USD</p>
        <p>{row.defaults}</p><p role="status">{batchMessage(row.outcome)}</p>
        {row.outcome?.status==='blocked' && <p>{row.outcome.reason} · {row.outcome.date}</p>}
        {row.outcome?.status==='conflict' && <><p>На дате {row.outcome.date} уже есть запись с другим временем.</p>
          <button type="button" disabled={busy} onClick={()=>persistBatch(batch.map(r=>r===row ? {...r,item:{...r.item,confirmation:{...r.item.confirmation,conflictToken:row.outcome?.status==='conflict' ? row.outcome.conflictToken : null}},outcome:undefined} : r))}>Подтверждаю занятую дату для «{row.label}»</button></>}
      </div>)}
      {busy && <p role="status">Обработка выбранных черновиков…</p>}
      <button type="button" className="btn btn-primary" disabled={busy || !batch.some(r=>!r.outcome || ['unknown','unavailable'].includes(r.outcome.status))} onClick={submitBatch}>
        {batch.some(r=>r.outcome?.status==='unknown') ? 'Повторить запросы с неизвестным результатом' : 'Подтвердить выбранные туры'}</button>
      <button type="button" className="btn btn-secondary" disabled={busy || batch.some(r=>r.outcome?.status==='unknown')} onClick={()=>{persistBatch([]);setSelected([]);}}>Закрыть результаты / выбрать заново</button>
      <p>Для устаревших данных, изменившихся конфликтов и ошибок полей откройте черновик заново, сохраните правки и повторите просмотр.</p>
    </div>}
    {!detail && !batch.length && <ul style={{listStyle:'none',padding:0,display:'grid',gap:8}}>{items.map(item => <li key={item.id}>
      <label><input type="checkbox" aria-label={`Выбрать ${item.title || item.id}`} disabled={busy || !eligible(item) || (!selected.includes(item.id) && selected.length >= 20)} checked={selected.includes(item.id)} onChange={e=>setSelected(old=>e.target.checked?[...old,item.id]:old.filter(id=>id!==item.id))} /> Выбрать для создания{!eligible(item) && ' · Сначала исправьте и сохраните черновик'}</label>
      <button type="button" className="btn btn-secondary" style={{width:'100%',textAlign:'left',display:'block',overflowWrap:'anywhere',whiteSpace:'normal'}} disabled={busy} onClick={() => open(item.id)}>
        Google Calendar · {item.state === 'source_removed' ? 'Источник отменён или удалён' : item.title || 'Без названия'}
        {item.state === 'candidate' && <><br />Черновик · {item.startDate} — {item.endDate}<br />
          Ставка за день: {item.dailyRate === null ? 'не указана' : `${item.dailyRate} USD`}
          {item.sourceChanged && <><br />Источник изменился</>}
          {item.requiresCorrection && <><br />Нужно исправить интервал или поля</>}</>}
      </button>
    </li>)}</ul>}
    {!detail && cursor && <button type="button" className="btn btn-secondary" disabled={busy} onClick={() => void request(async current => {
      const page = await client.candidates(account, generation, cursor);
      if (current()) { setItems(old => [...old, ...page.candidates]); setCursor(page.nextCursor); }
    })}>Ещё черновики</button>}
    {detail && <>
      <button type="button" className="btn btn-secondary" disabled={busy} onClick={() => {setDetail(undefined);setIgnore(false);setReview(undefined);setWarning('');setError('');}}>К списку черновиков</button>
      {detail.state === 'source_removed' ? <p role="status">Событие отменено или удалено в Google. Черновик скрыт; туры не изменены.</p> :
        detail.draft && <CandidateEditor key={detail.version} detail={detail} busy={busy || !!review} onSave={save} onReview={() => {setReview({generation:detail.generation,version:detail.version,requestId:crypto.randomUUID(),conflictToken:null});setWarning('');setError('');}} />}
      {review && detail.draft && <div role="dialog" aria-label="Создать тур из черновика?" style={{padding:12,border:'1px solid var(--color-border)',borderRadius:12,display:'grid',gap:12}}>
        <h4>Создать тур из черновика?</h4>
        <p>{detail.draft.title} · {detail.draft.city}</p>
        <p>{detail.draft.startDate} — {detail.draft.endDate} · {detail.draft.startTime ? `${detail.draft.startTime}–${detail.draft.endTime} каждый день` : 'Весь день'}</p>
        <p>Ставка за день: {detail.dailyRate} USD · Оценка за все дни: {detail.estimatedTotal} USD</p>
        <p>Статус: {detail.draft.status === 'reserved' ? 'Бронь' : 'Подтверждён'} · Оплата: {detail.draft.paymentStatus === 'unpaid' ? 'Не оплачен' : 'Оплачен'}</p>
        <p>После подтверждения тур займёт даты и будет учитываться в календаре, доходах и напоминаниях по обычным правилам Guide OS. Изменения Google не переписывают созданный тур.</p>
        {warning && <p role="alert">{warning}</p>}
        <button type="button" className="btn btn-secondary" disabled={busy} onClick={() => {setReview(undefined);setWarning('');}}>Отмена создания</button>
        <button type="button" className="btn btn-primary" disabled={busy || unavailable} onClick={() => void request(async current => {
          const result = await client.confirmCandidate(account, detail.id, review);
          if (!current()) return;
          if (result.status === 'created') {
            setItems(old => old.filter(c => c.id !== detail.id));setDetail(undefined);setReview(undefined);
            setCreated(true);setNotice('Тур создан. Обновите календарь, чтобы увидеть изменения.');
          } else if (result.status === 'conflict') {
            setReview({...review,conflictToken:result.conflictToken});
            setWarning(`На дате ${result.date} уже есть запись с другим временем. Подтвердите создание на этой дате.`);
          } else if (result.status === 'blocked') {
            setReview(undefined);setNotice(result.reason);
          } else {
            setReview(undefined);setNotice('Календарь изменился. Проверьте данные и повторите подтверждение.');
          }
        }, true)}>{review.conflictToken ? 'Создать на этой дате' : 'Да, создать тур'}</button>
      </div>}
      {!ignore ? <button type="button" className="btn btn-secondary" disabled={busy || !!review} onClick={() => setIgnore(true)}>Игнорировать</button> :
        <div role="dialog" aria-label="Игнорировать черновик?" style={{padding:12,border:'1px solid var(--color-border)',borderRadius:12,display:'grid',gap:12}}>
          <p>Черновик будет скрыт и не вернётся при повторной загрузке. Событие Google и туры не изменятся.</p>
          <button type="button" className="btn btn-secondary" disabled={busy} onClick={() => setIgnore(false)}>Отмена</button>
          <button type="button" className="btn btn-primary" disabled={busy} onClick={() => void request(async current => {
            await client.ignoreCandidate(account, detail.id, generation, detail.version);
            if (current()) {setItems(old => old.filter(c => c.id !== detail.id));setDetail(undefined);setIgnore(false);setNotice('Черновик игнорируется.');}
          })}>Да, игнорировать</button>
        </div>}
    </>}
  </section>;
}

function CandidateEditor({detail,busy,onSave,onReview}: {detail: GoogleCandidateDetail;busy:boolean;onSave:(edit:GoogleCandidateEdit)=>void;onReview:()=>void}) {
  const [draft,setDraft] = useState<GoogleCandidateDraft>(detail.draft!);
  const [rate,setRate] = useState(detail.dailyRate ?? '');
  const [reviewSource,setReviewSource] = useState(false);
  const [intervalReviewed,setIntervalReviewed] = useState(false);
  const [dirty,setDirty] = useState(false);
  const field = (key: keyof GoogleCandidateDraft, value: string | null) => {setDraft(d => ({...d,[key]:value}));setDirty(true);};
  const changed = detail.sourceChanged !== false;
  return <form aria-label="Редактор черновика Google Calendar" onSubmit={e => {e.preventDefault();onSave({generation:detail.generation,version:detail.version,
    draft,dailyRate:rate === '' ? null : rate,reviewSource,intervalReviewed});}} style={{display:'grid',gap:12}}>
    <h4>Google Calendar · Черновик</h4>
    {changed && <p role="status">{detail.sourceChanged === null ? 'Проверьте источник: история просмотренной версии недоступна.' :
      'Источник изменился. Ваши правки сохранены; они не заменяются автоматически.'}</p>}
    {detail.source && <details><summary>Текущая версия источника Google</summary>
      <p>{detail.source.title}</p><p>{detail.source.startDate} — {detail.source.endDate}</p>
      <p>Исходные границы Google, конец не включается: {detail.sourceInterval?.start?.dateTime ?? detail.sourceInterval?.start?.date} — {detail.sourceInterval?.end?.dateTime ?? detail.sourceInterval?.end?.date}</p>
      <p>{detail.source.city}</p><p style={{whiteSpace:'pre-wrap'}}>{detail.source.notes}</p>
    </details>}
    {detail.requiresCorrection && <p role="alert">Исправьте интервал или пустые поля. Ночной интервал нельзя сохранить с окончанием раньше начала.
      Для многодневного тура время задаётся на каждый день, а не как непрерывный интервал Google. Можно отключить время, сохранив полные даты.</p>}
    <label>Название<input className="form-input" value={draft.title} required maxLength={1024} disabled={busy} onChange={e => field('title',e.target.value)} /></label>
    <label>Город / место<input className="form-input" value={draft.city} maxLength={4096} disabled={busy} onChange={e => field('city',e.target.value)} /></label>
    <label>Дата начала<input className="form-input" type="date" value={draft.startDate} required disabled={busy} onChange={e => field('startDate',e.target.value)} /></label>
    <label>Дата окончания<input className="form-input" type="date" value={draft.endDate} required disabled={busy} onChange={e => field('endDate',e.target.value)} /></label>
    <p>Сохраняются полные даты, в том числе прошедшие дни уже начавшегося события.</p>
    <label><input type="checkbox" checked={draft.startTime !== null || draft.endTime !== null} disabled={busy} onChange={e => {
      setDraft(d => ({...d,startTime:e.target.checked?'09:00':null,endTime:e.target.checked?'18:00':null}));setDirty(true);
    }} /> Указать время на каждый день</label>
    {(draft.startTime !== null || draft.endTime !== null) && <>
      <label>Время начала<input className="form-input" type="time" value={draft.startTime ?? ''} required disabled={busy} onChange={e => field('startTime',e.target.value)} /></label>
      <label>Время окончания<input className="form-input" type="time" value={draft.endTime ?? ''} required disabled={busy} onChange={e => field('endTime',e.target.value)} /></label>
    </>}
    {detail.requiresCorrection && <label><input type="checkbox" checked={intervalReviewed} disabled={busy} onChange={e => setIntervalReviewed(e.target.checked)} /> Я исправил интервал и проверил полные даты</label>}
    <label>Ставка за день, USD<input className="form-input" inputMode="numeric" pattern="0|[1-9][0-9]*" value={rate} placeholder="Не указана" disabled={busy}
      onChange={e => {setRate(e.target.value);setDirty(true);}} /></label>
    <p>Пусто — ставка неизвестна. 0 — явно указанная нулевая ставка. Вводите ставку за один день; общую сумму мы не делим автоматически.</p>
    <p>{dirty ? 'После сохранения пересчитаем оценку за все дни.' : detail.estimatedTotal !== null ?
      `Оценка за все дни: ${detail.estimatedTotal} USD. Это не доход и не созданный тур.` : 'Оценка общей суммы пока недоступна.'}</p>
    <label>Статус черновика<select className="form-input" value={draft.status} disabled={busy} onChange={e => field('status',e.target.value)}>
      <option value="reserved">Бронь</option><option value="confirmed">Подтверждён</option></select></label>
    <label>Оплата черновика<select className="form-input" value={draft.paymentStatus} disabled={busy} onChange={e => field('paymentStatus',e.target.value)}>
      <option value="unpaid">Не оплачен</option><option value="paid">Оплачен</option></select></label>
    <label>Заметки<textarea className="form-input" value={draft.notes} maxLength={32768} disabled={busy} onChange={e => field('notes',e.target.value)} /></label>
    {changed && <label><input type="checkbox" checked={reviewSource} disabled={busy} onChange={e => setReviewSource(e.target.checked)} /> Отметить текущую версию источника просмотренной</label>}
    <button type="submit" className="btn btn-primary" disabled={busy}>Сохранить черновик</button>
    <p>Сохранение черновика не создаёт тур. Для создания сохраните правки и проверьте данные.</p>
    <button type="button" className="btn btn-primary" disabled={busy || dirty || detail.dailyRate === null || detail.requiresCorrection || detail.sourceChanged !== false}
      onClick={onReview}>Проверить и создать тур</button>
  </form>;
}
