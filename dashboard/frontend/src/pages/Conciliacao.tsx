/**
 * Conciliação LI — tela de revisão de matches Bradesco × AdvBox
 *
 * Funcionalidades:
 *  - Seleciona arquivo bank JSON salvo em workspace/finance/li/
 *  - Roda matching fuzzy banco × AdvBox ao vivo
 *  - Apresenta resultados em 4 tiers de confiança
 *  - Permite confirmar match → baixa date_payment no AdvBox + salva no ledger
 *  - Busca manual de transação AdvBox para itens "SEM MATCH"
 */

import { useState, useCallback, useEffect, useMemo } from 'react'
import {
  RefreshCw, CheckCircle2, XCircle, AlertTriangle, HelpCircle,
  ChevronDown, ChevronRight, Search, FileJson, GitMerge,
  Loader2, Check, X, BookOpen, Banknote, Zap, Database, Layers,
} from 'lucide-react'
import { api } from '../lib/api'

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

interface BankFile {
  name: string       // basename only — usado como bank_filename no review
  size_kb: number
  modified: string
}

interface BankItem {
  date: string
  amount: number
  description: string
  fitid?: string
  operationType?: string
  kind?: string
}

interface AdvboxItem {
  id: number
  description: string
  amount: number
  date_due?: string
  date_payment?: string
  competenceDate?: string
  historyDescription?: string
}

interface Candidate {
  advbox: AdvboxItem
  score: number
  name_score: number
  value_score: number
  date_score: number
  match_mode: string
  value_delta: number | null
}

interface LedgerHint {
  _key: string
  nome_extrato?: string | string[]
  cliente_real?: string
  tipo_relacao?: string
  sentido?: string
  match_mode?: string
  observacao?: string
}

interface ReviewItem {
  bank: BankItem
  ledger_hint: LedgerHint | null
  tier: 'auto' | 'suggest' | 'hypothesis' | 'none'
  best_score: number
  candidates: Candidate[]
}

interface AdvTransaction {
  id: number
  description: string
  amount: string
  date_due?: string
  lawsuit_id?: number
  lawsuit_name?: string
  date_payment?: string | null
}

interface ReviewResult {
  bank_total: number
  noise_skipped: number
  matched_count: number
  stats: { auto: number; suggest: number; hypothesis: number; none: number }
  results: ReviewItem[]
  adv_transactions: AdvTransaction[]
  generated_at: string
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

function fmtBRL(v: number) {
  return new Intl.NumberFormat('pt-BR', { style: 'currency', currency: 'BRL' }).format(v)
}

function fmtDate(d: string) {
  if (!d) return '–'
  const [y, m, dd] = d.slice(0, 10).split('-')
  return `${dd}/${m}/${y}`
}

const TIER_LABEL: Record<string, string> = {
  auto: 'Auto',
  suggest: 'Sugerir',
  hypothesis: 'Hipótese',
  none: 'Sem match',
}

const TIER_COLOR: Record<string, string> = {
  auto: '#22c55e',
  suggest: '#f59e0b',
  hypothesis: '#f97316',
  none: '#ef4444',
}

const TIER_BG: Record<string, string> = {
  auto: 'rgba(34,197,94,0.06)',
  suggest: 'rgba(245,158,11,0.06)',
  hypothesis: 'rgba(249,115,22,0.06)',
  none: 'rgba(239,68,68,0.06)',
}

const TIER_BORDER: Record<string, string> = {
  auto: 'rgba(34,197,94,0.22)',
  suggest: 'rgba(245,158,11,0.22)',
  hypothesis: 'rgba(249,115,22,0.22)',
  none: 'rgba(239,68,68,0.22)',
}

const TIER_BG_ICON: Record<string, string> = {
  auto: 'rgba(34,197,94,0.10)',
  suggest: 'rgba(245,158,11,0.10)',
  hypothesis: 'rgba(249,115,22,0.10)',
  none: 'rgba(239,68,68,0.10)',
}

const TIER_BORDER_ICON: Record<string, string> = {
  auto: 'rgba(34,197,94,0.20)',
  suggest: 'rgba(245,158,11,0.20)',
  hypothesis: 'rgba(249,115,22,0.20)',
  none: 'rgba(239,68,68,0.20)',
}

function TierIcon({ tier, size = 14 }: { tier: string; size?: number }) {
  if (tier === 'auto') return <CheckCircle2 size={size} color={TIER_COLOR.auto} />
  if (tier === 'suggest') return <AlertTriangle size={size} color={TIER_COLOR.suggest} />
  if (tier === 'hypothesis') return <HelpCircle size={size} color={TIER_COLOR.hypothesis} />
  return <XCircle size={size} color={TIER_COLOR.none} />
}

function ScoreBar({ score, color }: { score: number; color: string }) {
  return (
    <div className="flex items-center gap-2">
      <div className="flex-1 h-1.5 rounded-full bg-[#21262d] overflow-hidden">
        <div
          className="h-full rounded-full transition-all duration-500"
          style={{ width: `${score}%`, backgroundColor: color }}
        />
      </div>
      <span className="text-xs tabular-nums w-9 text-right" style={{ color }}>{score.toFixed(0)}%</span>
    </div>
  )
}

// ---------------------------------------------------------------------------
// Skeleton
// ---------------------------------------------------------------------------

function SkeletonStatCard() {
  return (
    <div className="rounded-2xl border border-[#21262d] bg-[#161b22] p-5">
      <div className="flex items-start justify-between mb-3">
        <div className="h-9 w-9 rounded-xl bg-[#21262d] animate-pulse" />
      </div>
      <div className="h-8 w-16 rounded bg-[#21262d] animate-pulse mb-2" />
      <div className="h-3 w-20 rounded bg-[#21262d] animate-pulse" />
    </div>
  )
}

// ---------------------------------------------------------------------------
// StatCard de tier (padrão Overview/Costs)
// ---------------------------------------------------------------------------

function TierStatCard({ tier, count }: { tier: string; count: number }) {
  return (
    <div
      className="group relative rounded-2xl border p-5 transition-all duration-300"
      style={{
        backgroundColor: TIER_BG[tier],
        borderColor: TIER_BORDER[tier],
      }}
    >
      {/* Gradient accent topo */}
      <div
        className="absolute inset-x-0 top-0 h-px rounded-t-2xl"
        style={{
          background: `linear-gradient(90deg, transparent, ${TIER_COLOR[tier]}33, transparent)`,
        }}
      />

      <div className="flex items-start justify-between mb-3">
        <div
          className="flex items-center justify-center w-9 h-9 rounded-xl"
          style={{
            backgroundColor: TIER_BG_ICON[tier],
            border: `1px solid ${TIER_BORDER_ICON[tier]}`,
          }}
        >
          <TierIcon tier={tier} size={18} />
        </div>
      </div>

      <p className="text-3xl font-bold tracking-tight" style={{ color: TIER_COLOR[tier] }}>
        {count}
      </p>
      <p className="text-xs text-[#667085] mt-1">{TIER_LABEL[tier]}</p>
    </div>
  )
}

// ---------------------------------------------------------------------------
// Modal de confirmação
// ---------------------------------------------------------------------------

function ConfirmModal({
  item,
  candidate,
  onConfirm,
  onClose,
}: {
  item: ReviewItem
  candidate: Candidate
  onConfirm: (advboxId: number, datePayment: string, addToLedger: boolean, ledgerData: Record<string, string>) => void
  onClose: () => void
}) {
  const bankDate = item.bank.date?.slice(0, 10) ?? ''
  const [datePayment, setDatePayment] = useState(bankDate)
  const [addToLedger, setAddToLedger] = useState(!item.ledger_hint)
  const [ledgerCliente, setLedgerCliente] = useState(item.ledger_hint?.cliente_real ?? '')
  const [ledgerMatchMode, setLedgerMatchMode] = useState<string>(item.ledger_hint?.match_mode ?? 'exact')
  const [confirming, setConfirming] = useState(false)

  async function handleConfirm() {
    setConfirming(true)
    try {
      await onConfirm(candidate.advbox.id, datePayment, addToLedger, {
        nome_extrato: item.bank.description,
        cliente_real: ledgerCliente,
        tipo_relacao: 'pagador_por_cliente',
        sentido: item.bank.amount < 0 ? 'debito' : 'credito',
        confianca: candidate.score >= 85 ? 'alta' : 'media',
        match_mode: ledgerMatchMode,
      })
    } finally {
      setConfirming(false)
    }
  }

  return (
    <div className="fixed inset-0 bg-black/70 flex items-center justify-center z-50 p-4 backdrop-blur-sm">
      <div className="bg-[#161b22] border border-[#21262d] rounded-2xl w-full max-w-lg shadow-2xl">
        {/* Accent topo */}
        <div className="h-px bg-gradient-to-r from-transparent via-[#00FFA7]/25 to-transparent rounded-t-2xl" />

        <div className="p-6 space-y-5">
          {/* Header */}
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-2.5">
              <div className="flex items-center justify-center w-7 h-7 rounded-lg bg-[#00FFA7]/8 border border-[#00FFA7]/15">
                <GitMerge size={14} className="text-[#00FFA7]" />
              </div>
              <h3 className="text-base font-semibold text-[#e6edf3]">Confirmar match</h3>
            </div>
            <button
              onClick={onClose}
              className="flex items-center justify-center w-7 h-7 rounded-lg text-[#667085] hover:text-[#e6edf3] hover:bg-white/5 transition-colors"
            >
              <X size={16} />
            </button>
          </div>

          {/* Banco → AdvBox (visualização lado a lado) */}
          <div className="grid grid-cols-2 gap-3">
            <div className="bg-[#0d1117] rounded-xl p-3.5 space-y-1.5">
              <p className="text-[10px] font-medium text-[#667085] uppercase tracking-wider flex items-center gap-1">
                <Banknote size={10} />
                Banco
              </p>
              <p className="text-sm text-[#e6edf3] font-medium leading-snug line-clamp-2">
                {item.bank.description}
              </p>
              <div className="flex flex-col gap-0.5 text-xs text-[#667085]">
                <span>{fmtDate(item.bank.date)}</span>
                <span className={`font-semibold tabular-nums ${item.bank.amount < 0 ? 'text-red-400' : 'text-green-400'}`}>
                  {fmtBRL(item.bank.amount)}
                </span>
              </div>
            </div>

            <div className="bg-[#0d1117] rounded-xl p-3.5 space-y-1.5">
              <p className="text-[10px] font-medium text-[#667085] uppercase tracking-wider flex items-center gap-1">
                <BookOpen size={10} />
                AdvBox #{candidate.advbox.id}
              </p>
              <p className="text-sm text-[#e6edf3] font-medium leading-snug line-clamp-2">
                {candidate.advbox.description}
              </p>
              <div className="flex flex-col gap-0.5 text-xs text-[#667085]">
                <span>{fmtDate(candidate.advbox.date_due ?? '')}</span>
                <span className="font-semibold tabular-nums text-[#e6edf3]">
                  {fmtBRL(candidate.advbox.amount)}
                </span>
              </div>
              {candidate.value_delta !== null && Math.abs(candidate.value_delta) > 0.01 && (
                <span className="text-[10px] text-amber-400 tabular-nums">
                  Δ {fmtBRL(Math.abs(candidate.value_delta))}
                </span>
              )}
            </div>
          </div>

          {/* Score do match */}
          <div className="bg-[#0d1117] rounded-xl px-3.5 py-3">
            <ScoreBar score={candidate.score} color={TIER_COLOR[item.tier] ?? '#00FFA7'} />
          </div>

          {/* Data de pagamento */}
          <div className="space-y-1.5">
            <label className="text-xs font-medium text-[#667085] uppercase tracking-wider">
              Data de pagamento (AdvBox)
            </label>
            <input
              type="date"
              value={datePayment}
              onChange={e => setDatePayment(e.target.value)}
              className="w-full bg-[#0d1117] border border-[#21262d] rounded-xl px-3 py-2.5 text-sm text-[#e6edf3] focus:outline-none focus:border-[#00FFA7]/50 transition-colors"
            />
          </div>

          {/* Ledger */}
          <div className="space-y-2">
            <label className="flex items-center gap-2 cursor-pointer select-none">
              <input
                type="checkbox"
                checked={addToLedger}
                onChange={e => setAddToLedger(e.target.checked)}
                className="accent-[#00FFA7] w-3.5 h-3.5"
              />
              <span className="text-sm text-[#e6edf3]">Salvar no ledger</span>
              {item.ledger_hint && (
                <span className="text-xs text-[#00FFA7]/70 ml-auto font-mono">
                  {item.ledger_hint._key}
                </span>
              )}
            </label>

            {addToLedger && (
              <div className="pl-5 space-y-2 pt-1">
                <div>
                  <label className="text-xs text-[#667085] mb-1 block">Cliente real</label>
                  <input
                    type="text"
                    value={ledgerCliente}
                    onChange={e => setLedgerCliente(e.target.value)}
                    placeholder="ex: Erlan Bezerra"
                    className="w-full bg-[#0d1117] border border-[#21262d] rounded-lg px-3 py-2 text-sm text-[#e6edf3] focus:outline-none focus:border-[#00FFA7]/50 transition-colors"
                  />
                </div>
                <div>
                  <label className="text-xs text-[#667085] mb-1 block">Modo de match</label>
                  <select
                    value={ledgerMatchMode}
                    onChange={e => setLedgerMatchMode(e.target.value)}
                    className="w-full bg-[#0d1117] border border-[#21262d] rounded-lg px-3 py-2 text-sm text-[#e6edf3] focus:outline-none focus:border-[#00FFA7]/50 transition-colors"
                  >
                    <option value="exact">exact — valor deve bater</option>
                    <option value="name_only">name_only — valor variável (juros, mora)</option>
                  </select>
                </div>
              </div>
            )}
          </div>

          {/* Botões */}
          <div className="flex gap-3 pt-1">
            <button
              onClick={onClose}
              className="flex-1 py-2.5 rounded-xl border border-[#21262d] text-sm text-[#667085] hover:text-[#e6edf3] hover:border-[#e6edf3]/20 transition-colors"
            >
              Cancelar
            </button>
            <button
              onClick={handleConfirm}
              disabled={confirming || !datePayment}
              className="flex-1 py-2.5 rounded-xl bg-[#00FFA7] text-black text-sm font-semibold hover:bg-[#00FFA7]/90 transition-colors disabled:opacity-40 disabled:cursor-not-allowed flex items-center justify-center gap-2"
            >
              {confirming ? <Loader2 size={14} className="animate-spin" /> : <Check size={14} />}
              {confirming ? 'Salvando…' : 'Confirmar'}
            </button>
          </div>
        </div>
      </div>
    </div>
  )
}

// ---------------------------------------------------------------------------
// ComposicaoPanel — slide-over painel de composição N:1
// ---------------------------------------------------------------------------

function ComposicaoPanel({
  item,
  advTransactions,
  onClose,
  onSuccess,
}: {
  item: ReviewItem
  advTransactions: AdvTransaction[]
  onClose: () => void
  onSuccess: (ids: number[]) => void
}) {
  const bankAmount = Math.abs(item.bank.amount)
  const [selected, setSelected] = useState<Set<number>>(new Set())
  const [datePayment, setDatePayment] = useState(item.bank.date?.slice(0, 10) ?? '')
  const [search, setSearch] = useState('')
  const [submitting, setSubmitting] = useState(false)
  const [submitError, setSubmitError] = useState<string | null>(null)

  const filtered = useMemo(() => {
    const q = search.toLowerCase()
    return advTransactions.filter(t =>
      !q ||
      t.description.toLowerCase().includes(q) ||
      t.amount.includes(q) ||
      (t.lawsuit_name ?? '').toLowerCase().includes(q)
    )
  }, [advTransactions, search])

  const sum = useMemo(() => {
    let s = 0
    for (const t of advTransactions) {
      if (selected.has(t.id)) s += parseFloat(t.amount)
    }
    return s
  }, [advTransactions, selected])

  const diff = Math.abs(sum - bankAmount)
  const closed = diff < 0.02
  const canConfirm = closed && datePayment && selected.size > 0

  function toggleSelect(id: number, disabled: boolean) {
    if (disabled) return
    setSelected(prev => {
      const next = new Set(prev)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
  }

  async function handleSubmit() {
    setSubmitting(true)
    setSubmitError(null)
    try {
      await api.post('/conciliacao/confirm-multi', {
        bank_description: item.bank.description,
        bank_amount: bankAmount,
        advbox_ids: Array.from(selected),
        date_payment: datePayment,
      })
      onSuccess(Array.from(selected))
    } catch (e: unknown) {
      setSubmitError(e instanceof Error ? e.message : String(e))
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <>
      {/* Overlay */}
      <div
        className="fixed inset-0 bg-black/50 z-40 backdrop-blur-sm"
        onClick={onClose}
      />

      {/* Painel */}
      <div className="fixed top-0 right-0 h-full w-full max-w-[480px] bg-[#161b22] border-l border-[#21262d] z-50 flex flex-col shadow-2xl">
        {/* Accent topo */}
        <div className="h-px bg-gradient-to-r from-transparent via-[#00FFA7]/25 to-transparent flex-shrink-0" />

        {/* Header */}
        <div className="flex items-start justify-between p-5 border-b border-[#21262d] flex-shrink-0">
          <div className="flex-1 min-w-0 pr-3">
            <div className="flex items-center gap-2 mb-1">
              <Layers size={15} className="text-[#00FFA7] flex-shrink-0" />
              <span className="text-sm font-semibold text-[#e6edf3]">Modo Composição</span>
            </div>
            <p className="text-xs text-[#667085] truncate">{item.bank.description}</p>
            <p className="text-base font-bold text-red-400 tabular-nums mt-0.5">
              {fmtBRL(item.bank.amount)} · {fmtDate(item.bank.date)}
            </p>
          </div>
          <button
            onClick={onClose}
            className="flex items-center justify-center w-7 h-7 rounded-lg text-[#667085] hover:text-[#e6edf3] hover:bg-white/5 transition-colors flex-shrink-0"
          >
            <X size={16} />
          </button>
        </div>

        {/* Barra de soma */}
        <div
          className="mx-5 mt-4 rounded-xl p-3.5 border flex-shrink-0"
          style={{
            backgroundColor: closed ? 'rgba(34,197,94,0.06)' : 'rgba(239,68,68,0.06)',
            borderColor: closed ? 'rgba(34,197,94,0.25)' : 'rgba(239,68,68,0.25)',
          }}
        >
          <div className="flex items-center justify-between mb-1.5">
            <span className="text-xs text-[#667085] uppercase tracking-wider">Soma selecionada</span>
            <span
              className="text-xs font-semibold"
              style={{ color: closed ? '#22c55e' : '#ef4444' }}
            >
              {closed ? '✅ Fechado' : `⚠️ Diferença ${fmtBRL(diff)}`}
            </span>
          </div>
          <div className="flex items-baseline gap-2">
            <span
              className="text-xl font-bold tabular-nums"
              style={{ color: closed ? '#22c55e' : '#e6edf3' }}
            >
              {fmtBRL(sum)}
            </span>
            <span className="text-sm text-[#667085]">/ {fmtBRL(bankAmount)}</span>
          </div>
          <div className="mt-2 h-1.5 rounded-full bg-[#21262d] overflow-hidden">
            <div
              className="h-full rounded-full transition-all duration-300"
              style={{
                width: `${Math.min((sum / bankAmount) * 100, 100)}%`,
                backgroundColor: closed ? '#22c55e' : sum > bankAmount ? '#ef4444' : '#f59e0b',
              }}
            />
          </div>
          <p className="text-[10px] text-[#667085] mt-1.5">
            {selected.size} lançamento{selected.size !== 1 ? 's' : ''} selecionado{selected.size !== 1 ? 's' : ''}
          </p>
        </div>

        {/* Data de pagamento */}
        <div className="mx-5 mt-3 flex-shrink-0">
          <label className="text-xs font-medium text-[#667085] uppercase tracking-wider block mb-1.5">
            Data de pagamento
          </label>
          <input
            type="date"
            value={datePayment}
            onChange={e => setDatePayment(e.target.value)}
            className="w-full bg-[#0d1117] border border-[#21262d] rounded-xl px-3 py-2 text-sm text-[#e6edf3] focus:outline-none focus:border-[#00FFA7]/50 transition-colors"
          />
        </div>

        {/* Busca */}
        <div className="mx-5 mt-3 flex-shrink-0">
          <div className="relative">
            <Search size={13} className="absolute left-3 top-1/2 -translate-y-1/2 text-[#667085]" />
            <input
              type="text"
              placeholder="Buscar por descrição, valor ou processo…"
              value={search}
              onChange={e => setSearch(e.target.value)}
              className="w-full bg-[#0d1117] border border-[#21262d] rounded-xl pl-8 pr-3 py-2 text-sm text-[#e6edf3] placeholder:text-[#3d444d] focus:outline-none focus:border-[#00FFA7]/50 transition-colors"
            />
          </div>
        </div>

        {/* Lista scrollável */}
        <div className="flex-1 overflow-y-auto mx-5 mt-3 space-y-1.5 pb-3">
          {filtered.length === 0 && (
            <p className="text-sm text-[#667085] italic py-4 text-center">
              Nenhum lançamento encontrado.
            </p>
          )}
          {filtered.map(t => {
            const isSelected = selected.has(t.id)
            const isDisabled = !!t.date_payment

            return (
              <button
                key={t.id}
                onClick={() => toggleSelect(t.id, isDisabled)}
                disabled={isDisabled}
                className={`w-full text-left rounded-xl border p-3 transition-all duration-150 ${
                  isDisabled
                    ? 'opacity-40 cursor-not-allowed border-[#21262d] bg-[#0d1117]/40'
                    : isSelected
                      ? 'border-[#00FFA7]/40 bg-[#00FFA7]/6 hover:bg-[#00FFA7]/10'
                      : 'border-[#21262d] bg-[#0d1117]/40 hover:border-[#21262d] hover:bg-[#0d1117]/70'
                }`}
              >
                <div className="flex items-start gap-2.5">
                  <div
                    className={`mt-0.5 flex-shrink-0 w-4 h-4 rounded flex items-center justify-center border transition-colors ${
                      isSelected
                        ? 'bg-[#00FFA7] border-[#00FFA7]'
                        : 'border-[#30363d] bg-transparent'
                    }`}
                  >
                    {isSelected && <Check size={10} className="text-black" />}
                  </div>
                  <div className="flex-1 min-w-0">
                    <div className="flex items-baseline justify-between gap-2">
                      <p className="text-xs text-[#e6edf3] font-medium truncate">
                        #{t.id} · {t.description}
                      </p>
                      <span className={`text-xs font-semibold tabular-nums flex-shrink-0 ${isSelected ? 'text-[#00FFA7]' : 'text-[#8b949e]'}`}>
                        {fmtBRL(parseFloat(t.amount))}
                      </span>
                    </div>
                    <div className="flex items-center gap-2 mt-0.5 flex-wrap">
                      {t.date_due && (
                        <span className="text-[10px] text-[#667085]">Vence: {fmtDate(t.date_due)}</span>
                      )}
                      {t.lawsuit_name && (
                        <span className="text-[10px] text-[#667085] truncate max-w-[160px]">
                          {t.lawsuit_name}
                        </span>
                      )}
                      {isDisabled && (
                        <span className="text-[10px] font-medium text-green-400/70 bg-green-400/10 px-1.5 py-0.5 rounded">
                          já baixado
                        </span>
                      )}
                    </div>
                  </div>
                </div>
              </button>
            )
          })}
        </div>

        {/* Erro de submit */}
        {submitError && (
          <div className="mx-5 mb-2 flex items-start gap-2 text-xs text-red-400 bg-red-400/6 border border-red-400/20 rounded-xl px-3 py-2.5 flex-shrink-0">
            <XCircle size={13} className="flex-shrink-0 mt-0.5" />
            <span>{submitError}</span>
          </div>
        )}

        {/* Footer */}
        <div className="p-5 border-t border-[#21262d] flex-shrink-0 flex gap-3">
          <button
            onClick={onClose}
            className="flex-1 py-2.5 rounded-xl border border-[#21262d] text-sm text-[#667085] hover:text-[#e6edf3] hover:border-[#e6edf3]/20 transition-colors"
          >
            Cancelar
          </button>
          <button
            onClick={handleSubmit}
            disabled={!canConfirm || submitting}
            className="flex-1 py-2.5 rounded-xl bg-[#00FFA7] text-black text-sm font-semibold hover:bg-[#00FFA7]/90 transition-colors disabled:opacity-40 disabled:cursor-not-allowed flex items-center justify-center gap-2"
          >
            {submitting ? <Loader2 size={14} className="animate-spin" /> : <Check size={14} />}
            {submitting ? 'Salvando…' : 'Confirmar composição'}
          </button>
        </div>
      </div>
    </>
  )
}

// ---------------------------------------------------------------------------
// ReviewCard — card individual de transação bancária
// ---------------------------------------------------------------------------

function ReviewCard({
  item,
  onConfirm,
  onComposicao,
}: {
  item: ReviewItem
  onConfirm: (item: ReviewItem, candidate: Candidate) => void
  onComposicao: (item: ReviewItem) => void
}) {
  const [expanded, setExpanded] = useState(item.tier !== 'auto')
  const top = item.candidates[0]

  return (
    <div
      className="rounded-xl border transition-all duration-200 hover:brightness-110"
      style={{
        backgroundColor: TIER_BG[item.tier],
        borderColor: TIER_BORDER[item.tier],
      }}
    >
      {/* Header da transação bancária */}
      <button
        className="w-full flex items-start gap-3 p-4 text-left"
        onClick={() => setExpanded(e => !e)}
      >
        <div className="mt-0.5 flex-shrink-0">
          <TierIcon tier={item.tier} size={15} />
        </div>
        <div className="flex-1 min-w-0">
          <div className="flex items-baseline justify-between gap-2">
            <p className="text-sm text-[#e6edf3] font-medium truncate">
              {item.bank.description}
            </p>
            <span
              className={`text-sm font-semibold tabular-nums flex-shrink-0 ${item.bank.amount < 0 ? 'text-red-400' : 'text-green-400'}`}
            >
              {fmtBRL(item.bank.amount)}
            </span>
          </div>
          <div className="flex items-center gap-3 mt-0.5 flex-wrap">
            <span className="text-xs text-[#667085]">{fmtDate(item.bank.date)}</span>
            {item.ledger_hint && (
              <span className="text-xs text-[#00FFA7]/75 flex items-center gap-1">
                <BookOpen size={10} />
                {item.ledger_hint._key}
                {item.ledger_hint.match_mode === 'name_only' && (
                  <span className="text-[#667085]">· name_only</span>
                )}
              </span>
            )}
            {top && (
              <span className="text-xs ml-auto flex-shrink-0" style={{ color: TIER_COLOR[item.tier] }}>
                {TIER_LABEL[item.tier]} · {top.score.toFixed(0)}%
              </span>
            )}
          </div>
        </div>
        <div className="flex-shrink-0 mt-0.5 text-[#667085]">
          {expanded ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
        </div>
      </button>

      {/* Candidatos expandidos */}
      {expanded && (
        <div
          className="border-t px-4 pb-4 pt-3 space-y-2"
          style={{ borderColor: TIER_BORDER[item.tier] }}
        >
          {/* Botão Composição */}
          <div className="flex justify-end pb-1">
            <button
              onClick={e => { e.stopPropagation(); onComposicao(item) }}
              className="flex items-center gap-1.5 px-2.5 py-1.5 rounded-lg text-xs font-medium text-[#00FFA7] border border-[#00FFA7]/25 bg-[#00FFA7]/6 hover:bg-[#00FFA7]/12 transition-colors"
            >
              <Layers size={11} />
              Composição
            </button>
          </div>

          {item.candidates.length === 0 ? (
            <p className="text-sm text-[#667085] italic py-2">
              Nenhum candidato AdvBox encontrado.
            </p>
          ) : (
            item.candidates.map((c, i) => (
              <div
                key={c.advbox.id}
                className="bg-[#0d1117]/70 rounded-lg p-3 flex items-start gap-3 hover:bg-[#0d1117] transition-colors group"
              >
                <div className="flex-1 min-w-0 space-y-1.5">
                  <div className="flex items-baseline justify-between gap-2">
                    <p className="text-xs text-[#e6edf3] truncate font-medium group-hover:text-white transition-colors">
                      #{c.advbox.id} · {c.advbox.description}
                    </p>
                    <span className="text-xs text-[#8b949e] flex-shrink-0 tabular-nums">
                      {fmtBRL(c.advbox.amount)}
                    </span>
                  </div>
                  <div className="flex gap-3 text-[11px] text-[#667085] flex-wrap">
                    <span>Vence: {fmtDate(c.advbox.date_due ?? '')}</span>
                    {c.advbox.date_payment && (
                      <span className="text-green-400/70">Pago: {fmtDate(c.advbox.date_payment)}</span>
                    )}
                    {c.value_delta !== null && Math.abs(c.value_delta) > 0.01 && (
                      <span className="text-amber-400 tabular-nums">
                        Δ {fmtBRL(c.value_delta)}
                      </span>
                    )}
                    {c.match_mode === 'name_only' && (
                      <span className="text-[#00FFA7]/60">name_only</span>
                    )}
                  </div>
                  <ScoreBar score={c.score} color={TIER_COLOR[item.tier] ?? '#00FFA7'} />
                  <div className="flex gap-4 text-[10px] text-[#667085]">
                    <span>Nome: {c.name_score.toFixed(0)}%</span>
                    <span>Valor: {c.value_score.toFixed(0)}%</span>
                    <span>Data: {c.date_score.toFixed(0)}%</span>
                  </div>
                </div>
                <button
                  onClick={() => onConfirm(item, c)}
                  className="flex-shrink-0 flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold transition-all"
                  style={{
                    backgroundColor: i === 0 ? TIER_COLOR[item.tier] + '20' : 'transparent',
                    color: i === 0 ? TIER_COLOR[item.tier] : '#667085',
                    border: `1px solid ${i === 0 ? TIER_COLOR[item.tier] + '40' : '#21262d'}`,
                  }}
                >
                  <Check size={11} />
                  Baixar
                </button>
              </div>
            ))
          )}

          {item.tier === 'none' && (
            <p className="text-[11px] text-[#667085] italic mt-1 pl-1">
              Nenhum candidato atingiu score ≥ 20%. Lançar manualmente no AdvBox.
            </p>
          )}
        </div>
      )}
    </div>
  )
}

// ---------------------------------------------------------------------------
// Página principal
// ---------------------------------------------------------------------------

const TIERS_ORDER: ReviewItem['tier'][] = ['none', 'hypothesis', 'suggest', 'auto']
const TIERS_LABEL: Record<string, string> = {
  none: 'Sem match',
  hypothesis: 'Hipótese (30–59%)',
  suggest: 'Sugerir (60–84%)',
  auto: 'Auto (≥ 85%)',
}

export default function Conciliacao() {
  const [bankFiles, setBankFiles] = useState<BankFile[]>([])
  const [selectedFile, setSelectedFile] = useState<string>('')
  const [advFile, setAdvFile] = useState<string>('')   // '' = live AdvBox; basename = cache local
  const [dateFrom, setDateFrom] = useState('2026-06-01')
  const [dateTo, setDateTo] = useState('2026-06-30')
  const [loading, setLoading] = useState(false)
  const [initializing, setInitializing] = useState(true)
  const [result, setResult] = useState<ReviewResult | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [collapsedTiers, setCollapsedTiers] = useState<Record<string, boolean>>({})

  // Modal de confirmação
  const [confirmItem, setConfirmItem] = useState<{ item: ReviewItem; candidate: Candidate } | null>(null)
  const [confirmedIds, setConfirmedIds] = useState<Set<string>>(new Set())
  const [toast, setToast] = useState<{ msg: string; ok: boolean } | null>(null)

  // Painel de composição
  const [composicaoItem, setComposicaoItem] = useState<ReviewItem | null>(null)

  // Carrega lista de arquivos ao montar
  useEffect(() => {
    api.get('/conciliacao/bank-files')
      .then((d: { files: BankFile[] }) => {
        setBankFiles(d.files)
        if (d.files.length > 0) setSelectedFile(d.files[0].name)
      })
      .catch(() => {})
      .finally(() => setInitializing(false))
  }, [])

  const runReview = useCallback(async () => {
    if (!selectedFile) return
    setLoading(true)
    setError(null)
    setResult(null)
    setConfirmedIds(new Set())
    try {
      const body: Record<string, string> = {
        bank_filename: selectedFile,   // basename only; path resolvido server-side
        date_from: dateFrom,
        date_to: dateTo,
      }
      if (advFile) body.adv_filename = advFile  // cache local; omitir = live AdvBox
      const data: ReviewResult = await api.post('/conciliacao/review', body)
      setResult(data)
    } catch (e: unknown) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setLoading(false)
    }
  }, [selectedFile, dateFrom, dateTo])

  async function handleConfirm(
    item: ReviewItem,
    candidate: Candidate,
    datePayment: string,
    addToLedger: boolean,
    ledgerData: Record<string, string>,
  ) {
    try {
      await api.post('/conciliacao/confirm', {
        advbox_id: candidate.advbox.id,
        date_payment: datePayment,
        bank_description: item.bank.description,
        add_to_ledger: addToLedger,
        ledger_entry: ledgerData,
      })
      const key = `${item.bank.fitid ?? item.bank.description}-${candidate.advbox.id}`
      setConfirmedIds(prev => new Set([...prev, key]))
      setConfirmItem(null)
      setToast({ msg: `AdvBox #${candidate.advbox.id} baixado — ${datePayment}`, ok: true })
      setTimeout(() => setToast(null), 4000)
    } catch (e: unknown) {
      setToast({ msg: e instanceof Error ? e.message : String(e), ok: false })
      setTimeout(() => setToast(null), 5000)
      throw e
    }
  }

  function handleComposicaoSuccess(ids: number[]) {
    // Marca cada ID confirmado na chave "composicao-{id}"
    setConfirmedIds(prev => {
      const next = new Set(prev)
      for (const id of ids) next.add(`composicao-${id}`)
      return next
    })
    setComposicaoItem(null)
    setToast({ msg: `${ids.length} lançamento${ids.length !== 1 ? 's' : ''} baixado${ids.length !== 1 ? 's' : ''} com sucesso`, ok: true })
    setTimeout(() => setToast(null), 4000)
  }

  function toggleTier(tier: string) {
    setCollapsedTiers(prev => ({ ...prev, [tier]: !prev[tier] }))
  }

  const tierGroups = result
    ? TIERS_ORDER.map(tier => ({
        tier,
        items: result.results.filter(r => r.tier === tier),
      })).filter(g => g.items.length > 0)
    : []

  return (
    <div className="p-6 max-w-[1200px] mx-auto space-y-6">
      {/* Título */}
      <div className="mb-2">
        <h1 className="text-2xl font-bold text-[#e6edf3] tracking-tight flex items-center gap-2.5">
          <div className="flex items-center justify-center w-9 h-9 rounded-xl bg-[#00FFA7]/8 border border-[#00FFA7]/15">
            <GitMerge size={18} className="text-[#00FFA7]" />
          </div>
          Conciliação LI
        </h1>
        <p className="text-sm text-[#667085] mt-1 ml-0.5">
          Matching fuzzy Bradesco × AdvBox com scoring de confiança
        </p>
      </div>

      {/* Controles */}
      <div className="bg-[#161b22] border border-[#21262d] rounded-2xl p-5 space-y-4 transition-all duration-300 hover:shadow-[0_0_32px_rgba(0,255,167,0.04)]">
        {/* Gradient accent topo */}
        <div className="relative">
          <div className="absolute -top-5 inset-x-0 h-px bg-gradient-to-r from-transparent via-[#00FFA7]/15 to-transparent rounded-t-2xl" />
        </div>

        <div className="grid grid-cols-1 sm:grid-cols-4 gap-4">
          {/* Seletor de arquivo bancário */}
          <div className="sm:col-span-1 space-y-1.5">
            <label className="text-xs font-medium text-[#667085] uppercase tracking-wider flex items-center gap-1.5">
              <FileJson size={11} />
              Extrato banco
            </label>
            <select
              value={selectedFile}
              onChange={e => setSelectedFile(e.target.value)}
              disabled={initializing}
              className="w-full bg-[#0d1117] border border-[#21262d] rounded-xl px-3 py-2.5 text-sm text-[#e6edf3] focus:outline-none focus:border-[#00FFA7]/50 transition-colors disabled:opacity-50"
            >
              {initializing && <option value="">Carregando…</option>}
              {!initializing && bankFiles.length === 0 && (
                <option value="">Nenhum arquivo encontrado</option>
              )}
              {bankFiles.map(f => (
                <option key={f.name} value={f.name}>
                  {f.name} ({f.size_kb}kb · {f.modified})
                </option>
              ))}
            </select>
          </div>

          {/* Fonte AdvBox */}
          <div className="sm:col-span-1 space-y-1.5">
            <label className="text-xs font-medium text-[#667085] uppercase tracking-wider flex items-center gap-1.5">
              <Database size={11} />
              Fonte AdvBox
            </label>
            <select
              value={advFile}
              onChange={e => setAdvFile(e.target.value)}
              disabled={initializing}
              className="w-full bg-[#0d1117] border border-[#21262d] rounded-xl px-3 py-2.5 text-sm text-[#e6edf3] focus:outline-none focus:border-[#00FFA7]/50 transition-colors disabled:opacity-50"
            >
              <option value="">⚡ Live AdvBox</option>
              {bankFiles.filter(f => f.name.startsWith('adv')).map(f => (
                <option key={f.name} value={f.name}>
                  📦 {f.name} ({f.modified})
                </option>
              ))}
            </select>
          </div>

          {/* Período AdvBox (de) */}
          <div className="space-y-1.5">
            <label className="text-xs font-medium text-[#667085] uppercase tracking-wider">
              Período AdvBox (de)
            </label>
            <input
              type="date"
              value={dateFrom}
              onChange={e => setDateFrom(e.target.value)}
              className="w-full bg-[#0d1117] border border-[#21262d] rounded-xl px-3 py-2.5 text-sm text-[#e6edf3] focus:outline-none focus:border-[#00FFA7]/50 transition-colors"
            />
          </div>
          <div className="space-y-1.5">
            <label className="text-xs font-medium text-[#667085] uppercase tracking-wider">
              Período AdvBox (até)
            </label>
            <input
              type="date"
              value={dateTo}
              onChange={e => setDateTo(e.target.value)}
              className="w-full bg-[#0d1117] border border-[#21262d] rounded-xl px-3 py-2.5 text-sm text-[#e6edf3] focus:outline-none focus:border-[#00FFA7]/50 transition-colors"
            />
          </div>
        </div>

        <div className="flex items-center gap-3">
          <button
            onClick={runReview}
            disabled={loading || !selectedFile}
            className="flex items-center gap-2 px-5 py-2.5 rounded-xl bg-[#00FFA7] text-black font-semibold text-sm hover:bg-[#00FFA7]/90 transition-colors disabled:opacity-40 disabled:cursor-not-allowed"
          >
            {loading ? (
              <Loader2 size={15} className="animate-spin" />
            ) : (
              <Search size={15} />
            )}
            {loading ? 'Analisando…' : 'Analisar'}
          </button>

          {loading && (
            <span className="text-xs text-[#667085] animate-pulse">
              Buscando transações AdvBox e calculando scores…
            </span>
          )}
        </div>

        {error && (
          <div className="flex items-start gap-2.5 text-sm text-red-400 bg-red-400/6 border border-red-400/20 rounded-xl px-4 py-3">
            <XCircle size={15} className="flex-shrink-0 mt-0.5" />
            <span>{error}</span>
          </div>
        )}
      </div>

      {/* Estatísticas — skeleton durante loading */}
      {loading && !result && (
        <div className="grid grid-cols-2 sm:grid-cols-4 gap-3">
          <SkeletonStatCard />
          <SkeletonStatCard />
          <SkeletonStatCard />
          <SkeletonStatCard />
        </div>
      )}

      {/* Estatísticas reais */}
      {result && (
        <>
          <div className="grid grid-cols-2 sm:grid-cols-4 gap-3">
            {(['auto', 'suggest', 'hypothesis', 'none'] as const).map(tier => (
              <TierStatCard key={tier} tier={tier} count={result.stats[tier]} />
            ))}
          </div>

          {/* Metadados da análise */}
          <div className="flex items-center gap-2 text-xs text-[#667085] bg-[#161b22] border border-[#21262d] rounded-xl px-4 py-2.5">
            <Zap size={11} className="text-[#00FFA7]/60 flex-shrink-0" />
            <span>
              <span className="text-[#8b949e]">{result.bank_total}</span> transações bancárias
              {' · '}
              <span className="text-[#8b949e]">{result.noise_skipped}</span> ruído filtrado
              {' · '}
              <span className="text-[#00FFA7]/80">{confirmedIds.size}</span> confirmados nesta sessão
            </span>
            <span className="ml-auto flex-shrink-0">
              {new Date(result.generated_at).toLocaleString('pt-BR', {
                day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit',
              })}
            </span>
          </div>
        </>
      )}

      {/* Estado vazio após análise */}
      {result && tierGroups.length === 0 && (
        <div className="text-center py-16">
          <div className="mx-auto mb-4 flex h-16 w-16 items-center justify-center rounded-2xl bg-[#161b22] border border-[#21262d]">
            <RefreshCw size={28} className="text-[#3F3F46]" />
          </div>
          <p className="text-[#667085]">Nenhum resultado encontrado para este período.</p>
          <p className="text-[#3F3F46] text-sm mt-1">
            Verifique o arquivo de extrato e o intervalo de datas AdvBox.
          </p>
        </div>
      )}

      {/* Grupos por tier */}
      {tierGroups.map(({ tier, items }) => (
        <div key={tier} className="space-y-2">
          {/* Cabeçalho do grupo */}
          <button
            className="w-full flex items-center gap-2 text-left py-1"
            onClick={() => toggleTier(tier)}
          >
            <div
              className="flex items-center justify-center w-6 h-6 rounded-lg flex-shrink-0"
              style={{
                backgroundColor: TIER_BG_ICON[tier],
                border: `1px solid ${TIER_BORDER_ICON[tier]}`,
              }}
            >
              <TierIcon tier={tier} size={12} />
            </div>
            <span className="text-sm font-semibold text-[#e6edf3]">
              {TIERS_LABEL[tier]}
            </span>
            <span
              className="text-xs font-medium tabular-nums px-1.5 py-0.5 rounded-md"
              style={{
                color: TIER_COLOR[tier],
                backgroundColor: TIER_BG_ICON[tier],
              }}
            >
              {items.length}
            </span>
            <div className="flex-1 border-t border-[#21262d] ml-1" />
            <span className="text-[#667085] flex-shrink-0">
              {collapsedTiers[tier] ? <ChevronRight size={14} /> : <ChevronDown size={14} />}
            </span>
          </button>

          {/* Cards de items */}
          {!collapsedTiers[tier] && (
            <div className="space-y-2 pl-1">
              {items.map((item, idx) => {
                const key = `${item.bank.fitid ?? item.bank.description}-${item.candidates[0]?.advbox.id}`
                const isConfirmed = confirmedIds.has(key)
                return (
                  <div key={idx} className={`transition-opacity duration-300 ${isConfirmed ? 'opacity-35' : ''}`}>
                    <ReviewCard
                      item={item}
                      onConfirm={(i, c) => setConfirmItem({ item: i, candidate: c })}
                      onComposicao={i => setComposicaoItem(i)}
                    />
                    {isConfirmed && (
                      <div className="flex items-center gap-1.5 text-xs text-green-400/80 mt-1 pl-4">
                        <CheckCircle2 size={11} />
                        Confirmado nesta sessão
                      </div>
                    )}
                  </div>
                )
              })}
            </div>
          )}
        </div>
      ))}

      {/* Modal de confirmação */}
      {confirmItem && (
        <ConfirmModal
          item={confirmItem.item}
          candidate={confirmItem.candidate}
          onConfirm={(_advId, date, addLedger, ledgerData) =>
            handleConfirm(confirmItem.item, confirmItem.candidate, date, addLedger, ledgerData)
          }
          onClose={() => setConfirmItem(null)}
        />
      )}

      {/* Painel de composição */}
      {composicaoItem && result && (
        <ComposicaoPanel
          item={composicaoItem}
          advTransactions={result.adv_transactions ?? []}
          onClose={() => setComposicaoItem(null)}
          onSuccess={handleComposicaoSuccess}
        />
      )}

      {/* Toast */}
      {toast && (
        <div
          className={`fixed bottom-6 right-6 flex items-center gap-2.5 px-4 py-3 rounded-xl text-sm font-medium shadow-2xl z-50 border transition-all duration-200 ${
            toast.ok
              ? 'bg-[#161b22] border-green-500/30 text-green-400'
              : 'bg-[#161b22] border-red-500/30 text-red-400'
          }`}
        >
          {toast.ok
            ? <CheckCircle2 size={15} className="flex-shrink-0" />
            : <XCircle size={15} className="flex-shrink-0" />
          }
          <span className="max-w-xs">{toast.msg}</span>
        </div>
      )}
    </div>
  )
}
