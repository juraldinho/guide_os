import { useEffect, useRef, useState } from 'react';
import {
  ApiError, getGoogleSourceSession, type GoogleConnectionClient,
  type GoogleDeletionAccount, type GoogleDeletionOutcome,
} from '@/api/httpClient';

interface Props {
  client: GoogleConnectionClient;
  session: number;
  onDeleted: (accountId: string) => void;
}

type DeletionNotice = { kind: 'deleted' } | { kind: 'stale' | 'unknown'; accountId: string };
type RequestTask = (signal: AbortSignal, isCurrent: () => boolean) => Promise<void>;

function errorMessage(code?: string) {
  if (code === 'auth_required' || code === 'auth_invalid' || code === 'source_session_changed') {
    return 'Сессия Mini App изменилась или истекла. Откройте приложение заново.';
  }
  if (code === 'forbidden') return 'У этой сессии нет доступа к данным Google Calendar.';
  return undefined;
}

export function GoogleIntegrationData({ client, session, onDeleted }: Props) {
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [accounts, setAccounts] = useState<GoogleDeletionAccount[]>();
  const [confirmation, setConfirmation] = useState<GoogleDeletionAccount>();
  const [notice, setNotice] = useState<DeletionNotice>();
  const [error, setError] = useState<string>();
  const currentRequest = useRef<AbortController>();
  const toggle = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    setOpen(false);
    setBusy(false);
    setAccounts(undefined);
    setConfirmation(undefined);
    setNotice(undefined);
    setError(undefined);
    return () => {
      currentRequest.current?.abort();
      currentRequest.current = undefined;
    };
  }, [client, session]);

  async function run(task: RequestTask) {
    if (currentRequest.current || getGoogleSourceSession() !== session) return;
    const request = new AbortController();
    currentRequest.current = request;
    const isCurrent = () => currentRequest.current === request && session === getGoogleSourceSession();
    setBusy(true);
    try {
      await task(request.signal, isCurrent);
    } finally {
      if (isCurrent()) {
        currentRequest.current = undefined;
        setBusy(false);
      }
    }
  }

  const discover: RequestTask = async (signal, isCurrent) => {
    setConfirmation(undefined);
    setAccounts(undefined);
    setError(undefined);
    try {
      const result = await client.deletionAccounts(signal, session);
      if (isCurrent()) setAccounts(result.accounts);
    } catch (failure) {
      if (isCurrent()) setError(errorMessage(failure instanceof ApiError ? failure.code : undefined)
        ?? 'Не удалось загрузить список аккаунтов. Обновите список.');
    }
  };

  function cancelConfirmation() {
    setConfirmation(undefined);
    toggle.current?.focus();
  }

  function submit() {
    if (!confirmation || !accounts?.includes(confirmation)) return;
    const { accountId, generation } = confirmation;
    void run(async (signal, isCurrent) => {
      setConfirmation(undefined);
      setNotice(undefined);
      setError(undefined);
      let result: GoogleDeletionOutcome;
      try {
        result = await client.deleteIntegrationData(accountId, generation, session, signal);
      } catch {
        result = { status: 'unknown' };
      }
      if (!isCurrent()) return;
      if (result.status === 'deleted') {
        setNotice({ kind: 'deleted' });
        onDeleted(accountId);
      } else if (result.status === 'unknown') {
        setNotice({ kind: 'unknown', accountId });
      } else if (result.code === 'connection_unavailable') {
        setNotice({ kind: 'stale', accountId });
      } else {
        setAccounts(undefined);
        setError(errorMessage(result.code) ?? 'Удаление отклонено. Обновите список и выберите аккаунт заново.');
        return;
      }
      await discover(signal, isCurrent);
    });
  }

  function toggleDiscovery() {
    setOpen(!open);
    setNotice(undefined);
    setConfirmation(undefined);
    if (!open) void run(discover);
  }

  const targetListed = notice && notice.kind !== 'deleted' && accounts
    ? accounts.some(row => row.accountId === notice.accountId) : undefined;

  return <div style={{ display: 'grid', gap: 12 }}>
    <button type="button" className="btn btn-secondary" ref={toggle} aria-expanded={open} disabled={busy}
      onClick={toggleDiscovery}>Удалить данные интеграции</button>
    {open && <div style={{ display: 'grid', gap: 12 }}>
      {busy && <p role="status">Загрузка данных аккаунтов…</p>}
      {error && <p role="alert">{error}</p>}
      {notice && <p role={notice.kind === 'deleted' ? 'status' : 'alert'}>
        {notice.kind === 'deleted' ? 'Данные интеграции удалены. Сохранённые туры остались в календаре.'
          : notice.kind === 'unknown' ? 'Не удалось подтвердить результат удаления.'
          : 'Аккаунт изменился или больше недоступен.'}
        {targetListed === true && ' Аккаунт по-прежнему в списке. Для удаления нужно подтвердить действие заново.'}
        {targetListed === false && ' Аккаунта больше нет в списке. Это не подтверждает, что его удалил этот запрос.'}
      </p>}
      {!busy && accounts?.length === 0 && <p>Нет аккаунтов с данными для удаления.</p>}
      {!busy && !confirmation && accounts?.map((row, index) => <div key={row.accountId} style={{ display: 'grid', gap: 6 }}>
        <p>Аккаунт {index + 1} · {row.status === 'connected' ? 'Подключение сохранено' : 'Отключён локально'}</p>
        <button type="button" className="btn btn-secondary" onClick={() => setConfirmation(row)}>
          Выбрать аккаунт {index + 1} для удаления</button>
      </div>)}
      {!busy && !confirmation && <button type="button" className="btn btn-secondary" onClick={() => void run(discover)}>
        Обновить список аккаунтов
      </button>}
      {confirmation && <div role="dialog" aria-label="Удалить данные Google Calendar?"
        onKeyDown={event => { if (event.key === 'Escape') cancelConfirmation(); }}
        style={{ display: 'grid', gap: 10, padding: 12, border: '1px solid var(--color-border)', borderRadius: 12 }}>
        <p>Будут удалены подключение, данные доступа, черновики и локальная история импорта, обзора и защиты от повторного импорта.</p>
        <p>Сохранённые туры и поля, скопированные из Google, останутся. Если позже импортировать те же события, могут появиться дубликаты туров.</p>
        <p>Разрешения в Google Account останутся. Общие записи защиты и существующие резервные копии сохраняются.</p>
        <details>
          <summary>Подробнее об удалении</summary>
          <p>Проверки безопасности могут по-прежнему блокировать повторное подключение. Старые квитанции применения изменений без однозначной привязки к аккаунту могут сохраниться. Незавершённые подключения Google этого пользователя придётся начать заново.</p>
        </details>
        <button type="button" className="btn btn-secondary" autoFocus onClick={cancelConfirmation}>Отмена</button>
        <button type="button" className="btn btn-danger" onClick={submit}>Да, удалить данные</button>
      </div>}
    </div>}
  </div>;
}
