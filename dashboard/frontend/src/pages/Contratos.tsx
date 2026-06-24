/**
 * Contratos e Honorários — CONTROLLER_LI
 *
 * Funcionalidades:
 *  - Lista de contratos com timeline visual de parcelas por status
 *  - Cadastro de contrato com entrada + N parcelas de valores personalizados
 *  - Validação de fechamento (entrada + parcelas == valor_total) em tempo real
 *  - Confirmação manual de recebimento (cruzamento OFX + confirmação gestor)
 *  - Painéis: Fluxo de Caixa | Inadimplência | Fila NF
 */

import { useState, useCallback, useEffect } from 'react'
import {
  FileText, Plus, X, Check, AlertTriangle, Clock, TrendingUp,
  RefreshCw, Loader2, ChevronDown, ChevronRight,
  Banknote, AlertCircle, Receipt, CheckCircle2, XCircle,
} from 'lucide-react'
import { api } from '../lib/api'

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

type TipoHonorario = 'inicial' | 'mensal' | 'exito' | 'sucumbencia' | 'consultoria'
type StatusParcela = 'previsto' | 'recebido' | 'atrasado'
type TipoParcela = 'entrada' | 'parcela'

interface Installment {
  id: number
  contract_id: number
  numero_parcela: number
  tipo: TipoParcela
  valor_parcela: number
  data_vencimento: string
  status: StatusParcela
  data_recebimento: string | null
  nf_numero: string | null
  is_honorario: boolean
  repasse_cliente: number | null
  base_nfs_e?: number
}

interface Contract {
  id: number
  lawsuit_id: number | null
  tipo_honorario: TipoHonorario
  valor_total: number
  installments?: Installment[]
  installment_count?: number
  recebido?: number
  previsto?: number
  atrasado?: number
}

interface CashflowResponse {
  period: string
  total_previsto: number
  total_atrasado: number
  parcelas: (Installment & { status_efetivo: StatusParcela })[]
  proveniencia: Proveniencia
}

interface OverdueResponse {
  total_atrasado: number
  count: number
  parcelas: (Installment & { dias_atraso: number })[]
  proveniencia: Proveniencia
}

interface SummaryResponse {
  month: string
  honorarios_recebidos: number
  honorarios_previstos: number
  total_a_repassar: number
  nfs_pendentes: number
  proveniencia: Proveniencia
}

interface NfPendingResponse {
  count: number
  total_base_tributavel: number
  parcelas: (Installment & { base_tributavel: number })[]
  proveniencia: Proveniencia
}

interface Proveniencia {
  data_verificacao: string
  fonte: string
  idade_dados: string
}

// Form types
interface InstallmentForm {
  numero_parcela: number
  tipo: TipoParcela
  valor_parcela: string
  data_vencimento: string
  is_honorario: boolean
  repasse_cliente: string
}

// ---------------------------------------------------------------------------
// Constants
// ---------------------------------------------------------------------------

const TIPO_LABEL: Record<TipoHonorario, string> = {
  inicial: 'Honorário Inicial',
  mensal: 'Honorário Mensal',
  exito: 'Honorário de Êxito',
  sucumbencia: 'Sucumbência',
  consultoria: 'Consultoria',
}

const TIPO_COLOR: Record<TipoHonorario, string> = {
  inicial: '#00FFA7',
  mensal: '#60a5fa',
  exito: '#f59e0b',
  sucumbencia: '#a78bfa',
  consultoria: '#34d399',
}

const STATUS_COLOR: Record<StatusParcela, string> = {
  previsto: '#f59e0b',
  recebido: '#00FFA7',
  atrasado: '#ef4444',
}

const STATUS_LABEL: Record<StatusParcela, string> = {
  previsto: 'Previsto',
  recebido: 'Recebido',
  atrasado: 'Atrasado',
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

function fmtBRL(v: number) {
  return new Intl.NumberFormat('pt-BR', { style: 'currency', currency: 'BRL' }).format(v)
}

function fmtDate(d: string | null) {
  if (!d) return '–'
  const [y, m, dd] = d.slice(0, 10).split('-')
  return `${dd}/${m}/${y}`
}

function currentMonth(): string {
  const now = new Date()
  return `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}`
}

function parseBRL(s: string): number {
  return parseFloat(s.replace(',', '.')) || 0
}

// ---------------------------------------------------------------------------
// Skeleton
// ---------------------------------------------------------------------------

function SkeletonCard() {
  return (
    <div className="rounded-2xl border border-[#21262d] bg-[#161b22] p-5 animate-pulse">
      <div className="flex items-center gap-3 mb-4">
        <div className="h-10 w-10 rounded-xl bg-[#21262d]" />
        <div className="flex-1">
          <div className="h-4 w-24 rounded bg-[#21262d] mb-2" />
          <div className="h-3 w-16 rounded bg-[#21262d]" />
        </div>
      </div>
      <div className="h-2 w-full rounded bg-[#21262d] mb-1" />
      <div className="h-2 w-3/4 rounded bg-[#21262d]" />
    </div>
  )
}

// ---------------------------------------------------------------------------
// StatCard
// ---------------------------------------------------------------------------

function StatCard({
  icon: Icon,
  label,
  value,
  color,
  sub,
}: {
  icon: React.ComponentType<{ size?: number; color?: string }>
  label: string
  value: string
  color: string
  sub?: string
}) {
  return (
    <div
      className="relative rounded-2xl border p-5 transition-all duration-300"
      style={{
        backgroundColor: `${color}08`,
        borderColor: `${color}22`,
      }}
    >
      <div
        className="absolute inset-x-0 top-0 h-px rounded-t-2xl"
        style={{ background: `linear-gradient(90deg, transparent, ${color}44, transparent)` }}
      />
      <div
        className="inline-flex items-center justify-center w-9 h-9 rounded-xl mb-3"
        style={{ backgroundColor: `${color}18`, border: `1px solid ${color}28` }}
      >
        <Icon size={16} color={color} />
      </div>
      <div className="text-2xl font-semibold tracking-tight" style={{ color }}>{value}</div>
      <div className="text-xs text-[#5a6b7f] mt-0.5">{label}</div>
      {sub && <div className="text-xs text-[#3d4a58] mt-1">{sub}</div>}
    </div>
  )
}

// ---------------------------------------------------------------------------
// InstallmentTimeline — bolhas horizontais por parcela
// ---------------------------------------------------------------------------

function InstallmentTimeline({ installments }: { installments: Installment[] }) {
  const sorted = [...installments].sort((a, b) => a.numero_parcela - b.numero_parcela)
  return (
    <div className="flex items-center gap-1.5 flex-wrap mt-3">
      {sorted.map((inst) => {
        const color = STATUS_COLOR[inst.status]
        return (
          <div
            key={inst.id}
            title={`${inst.tipo === 'entrada' ? 'Entrada' : `Parcela ${inst.numero_parcela}`} — ${fmtBRL(inst.valor_parcela)} — venc. ${fmtDate(inst.data_vencimento)} — ${STATUS_LABEL[inst.status]}`}
            className="relative flex items-center justify-center w-6 h-6 rounded-full text-[9px] font-bold cursor-default select-none"
            style={{
              backgroundColor: `${color}18`,
              border: `1.5px solid ${color}55`,
              color,
            }}
          >
            {inst.tipo === 'entrada' ? 'E' : inst.numero_parcela}
          </div>
        )
      })}
    </div>
  )
}

// ---------------------------------------------------------------------------
// ContractCard
// ---------------------------------------------------------------------------

function ContractCard({
  contract,
  onExpand,
  expanded,
  onConfirmReceipt,
}: {
  contract: Contract
  onExpand: () => void
  expanded: boolean
  onConfirmReceipt: (inst: Installment) => void
}) {
  const color = TIPO_COLOR[contract.tipo_honorario] ?? '#00FFA7'
  const installments = contract.installments ?? []
  const recebido = installments.filter(i => i.status === 'recebido').reduce((s, i) => s + i.valor_parcela, 0)
  const atrasado = installments.filter(i => i.status === 'atrasado').reduce((s, i) => s + i.valor_parcela, 0)
  const pct = contract.valor_total > 0 ? Math.round((recebido / contract.valor_total) * 100) : 0

  return (
    <div className="rounded-2xl border border-[#21262d] bg-[#161b22] overflow-hidden transition-all duration-300">
      {/* Top accent */}
      <div className="h-px w-full" style={{ background: `linear-gradient(90deg, transparent, ${color}44, transparent)` }} />

      <div className="p-5">
        {/* Header row */}
        <div className="flex items-start justify-between gap-3">
          <div className="flex items-center gap-3">
            <div
              className="inline-flex items-center justify-center w-9 h-9 rounded-xl shrink-0"
              style={{ backgroundColor: `${color}18`, border: `1px solid ${color}28` }}
            >
              <FileText size={16} color={color} />
            </div>
            <div>
              <div className="flex items-center gap-2">
                <span
                  className="text-xs font-medium px-2 py-0.5 rounded-full"
                  style={{ backgroundColor: `${color}18`, color, border: `1px solid ${color}28` }}
                >
                  {TIPO_LABEL[contract.tipo_honorario]}
                </span>
                {atrasado > 0 && (
                  <span className="text-xs font-medium px-2 py-0.5 rounded-full bg-[#ef444418] text-[#ef4444] border border-[#ef444428]">
                    {fmtBRL(atrasado)} atrasado
                  </span>
                )}
              </div>
              <div className="text-sm text-[#8b949e] mt-1">
                Processo #{contract.lawsuit_id ?? '–'} · {installments.length} parcelas
              </div>
            </div>
          </div>

          <div className="text-right shrink-0">
            <div className="text-lg font-semibold text-white">{fmtBRL(contract.valor_total)}</div>
            <div className="text-xs text-[#5a6b7f]">{pct}% recebido</div>
          </div>
        </div>

        {/* Progress bar */}
        <div className="mt-4 h-1.5 rounded-full bg-[#21262d] overflow-hidden">
          <div
            className="h-full rounded-full transition-all duration-500"
            style={{ width: `${pct}%`, backgroundColor: color }}
          />
        </div>

        {/* Timeline */}
        {installments.length > 0 && <InstallmentTimeline installments={installments} />}

        {/* Expand toggle */}
        <button
          onClick={onExpand}
          className="mt-3 flex items-center gap-1.5 text-xs text-[#5a6b7f] hover:text-[#8b949e] transition-colors"
        >
          {expanded ? <ChevronDown size={12} /> : <ChevronRight size={12} />}
          {expanded ? 'Ocultar parcelas' : 'Ver parcelas'}
        </button>
      </div>

      {/* Expanded installments table */}
      {expanded && installments.length > 0 && (
        <div className="border-t border-[#21262d]">
          <table className="w-full text-xs">
            <thead>
              <tr className="text-[#5a6b7f] border-b border-[#21262d]">
                <th className="text-left px-5 py-2.5 font-medium">#</th>
                <th className="text-left px-2 py-2.5 font-medium">Tipo</th>
                <th className="text-right px-2 py-2.5 font-medium">Valor</th>
                <th className="text-left px-2 py-2.5 font-medium">Vencimento</th>
                <th className="text-left px-2 py-2.5 font-medium">Status</th>
                <th className="text-left px-2 py-2.5 font-medium">NF</th>
                <th className="px-5 py-2.5" />
              </tr>
            </thead>
            <tbody>
              {[...installments]
                .sort((a, b) => a.numero_parcela - b.numero_parcela)
                .map((inst) => {
                  const sc = STATUS_COLOR[inst.status]
                  return (
                    <tr key={inst.id} className="border-b border-[#1a1f27] hover:bg-[#1a1f27] transition-colors">
                      <td className="px-5 py-2.5 text-[#8b949e]">
                        {inst.tipo === 'entrada' ? 'E' : inst.numero_parcela}
                      </td>
                      <td className="px-2 py-2.5 text-[#8b949e] capitalize">{inst.tipo}</td>
                      <td className="px-2 py-2.5 text-right text-white font-medium tabular-nums">
                        {fmtBRL(inst.valor_parcela)}
                      </td>
                      <td className="px-2 py-2.5 text-[#8b949e]">{fmtDate(inst.data_vencimento)}</td>
                      <td className="px-2 py-2.5">
                        <span
                          className="px-1.5 py-0.5 rounded text-[10px] font-medium"
                          style={{ color: sc, backgroundColor: `${sc}18` }}
                        >
                          {STATUS_LABEL[inst.status]}
                        </span>
                      </td>
                      <td className="px-2 py-2.5 text-[#5a6b7f]">
                        {inst.nf_numero ?? <span className="text-[#3d4a58]">–</span>}
                      </td>
                      <td className="px-5 py-2.5">
                        {inst.status !== 'recebido' && (
                          <button
                            onClick={() => onConfirmReceipt(inst)}
                            className="text-[#00FFA7] hover:text-[#00ffb380] transition-colors"
                            title="Confirmar recebimento"
                          >
                            <Check size={13} />
                          </button>
                        )}
                      </td>
                    </tr>
                  )
                })}
            </tbody>
          </table>
        </div>
      )}
    </div>
  )
}

// ---------------------------------------------------------------------------
// NovoContratoModal
// ---------------------------------------------------------------------------

function NovoContratoModal({ onClose, onSaved }: { onClose: () => void; onSaved: () => void }) {
  const [lawsuitId, setLawsuitId] = useState('')
  const [tipoHonorario, setTipoHonorario] = useState<TipoHonorario>('inicial')
  const [valorTotal, setValorTotal] = useState('')
  const [parcelas, setParcelas] = useState<InstallmentForm[]>([
    { numero_parcela: 0, tipo: 'entrada', valor_parcela: '', data_vencimento: '', is_honorario: true, repasse_cliente: '' },
    { numero_parcela: 1, tipo: 'parcela', valor_parcela: '', data_vencimento: '', is_honorario: true, repasse_cliente: '' },
  ])
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const totalParcelas = parcelas.reduce((s, p) => s + parseBRL(p.valor_parcela), 0)
  const vTotal = parseBRL(valorTotal)
  const fechado = vTotal > 0 && Math.abs(totalParcelas - vTotal) < 0.01

  function addParcela() {
    const next = parcelas.filter(p => p.tipo === 'parcela').length + 1
    setParcelas(prev => [...prev, {
      numero_parcela: next,
      tipo: 'parcela',
      valor_parcela: '',
      data_vencimento: '',
      is_honorario: true,
      repasse_cliente: '',
    }])
  }

  function removeParcela(idx: number) {
    setParcelas(prev => prev.filter((_, i) => i !== idx)
      .map((p, i) => p.tipo === 'entrada' ? p : { ...p, numero_parcela: i }))
  }

  function updateParcela(idx: number, field: keyof InstallmentForm, value: string | boolean) {
    setParcelas(prev => prev.map((p, i) => i === idx ? { ...p, [field]: value } : p))
  }

  async function handleSave() {
    if (!fechado) { setError('A soma das parcelas não fecha com o valor total.'); return }
    setSaving(true); setError(null)
    try {
      await api.post('/contracts', {
        lawsuit_id: lawsuitId ? parseInt(lawsuitId) : null,
        tipo_honorario: tipoHonorario,
        valor_total: vTotal,
        parcelas: parcelas.map(p => ({
          numero_parcela: p.numero_parcela,
          tipo: p.tipo,
          valor_parcela: parseBRL(p.valor_parcela),
          data_vencimento: p.data_vencimento,
          is_honorario: p.is_honorario,
          repasse_cliente: p.repasse_cliente ? parseBRL(p.repasse_cliente) : null,
        })),
      })
      onSaved()
      onClose()
    } catch (e: unknown) {
      setError(e instanceof Error ? e.message : 'Erro ao salvar contrato.')
    } finally {
      setSaving(false)
    }
  }

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-4">
      {/* Backdrop */}
      <div className="absolute inset-0 bg-black/70 backdrop-blur-sm" onClick={onClose} />

      <div className="relative w-full max-w-2xl rounded-2xl border border-[#21262d] bg-[#161b22] shadow-2xl overflow-hidden max-h-[90vh] flex flex-col">
        {/* Top accent */}
        <div className="h-px w-full bg-gradient-to-r from-transparent via-[#00FFA744] to-transparent" />

        {/* Header */}
        <div className="flex items-center justify-between px-6 py-4 border-b border-[#21262d]">
          <div className="flex items-center gap-2.5">
            <div className="w-8 h-8 rounded-xl bg-[#00FFA718] border border-[#00FFA728] flex items-center justify-center">
              <FileText size={14} color="#00FFA7" />
            </div>
            <span className="font-medium text-white">Novo Contrato de Honorários</span>
          </div>
          <button onClick={onClose} className="text-[#5a6b7f] hover:text-[#8b949e] transition-colors">
            <X size={16} />
          </button>
        </div>

        {/* Body */}
        <div className="flex-1 overflow-y-auto px-6 py-5 space-y-5">
          {/* Row 1: processo + tipo */}
          <div className="grid grid-cols-2 gap-4">
            <div>
              <label className="text-xs text-[#5a6b7f] mb-1.5 block">Processo (ID AdvBox)</label>
              <input
                type="number"
                placeholder="Ex: 1234"
                value={lawsuitId}
                onChange={e => setLawsuitId(e.target.value)}
                className="w-full rounded-xl border border-[#21262d] bg-[#0C111D] text-white text-sm px-3.5 py-2.5 placeholder-[#3d4a58] focus:outline-none focus:border-[#00FFA755] transition-colors"
              />
            </div>
            <div>
              <label className="text-xs text-[#5a6b7f] mb-1.5 block">Tipo de Honorário</label>
              <select
                value={tipoHonorario}
                onChange={e => setTipoHonorario(e.target.value as TipoHonorario)}
                className="w-full rounded-xl border border-[#21262d] bg-[#0C111D] text-white text-sm px-3.5 py-2.5 focus:outline-none focus:border-[#00FFA755] transition-colors"
              >
                {(Object.keys(TIPO_LABEL) as TipoHonorario[]).map(k => (
                  <option key={k} value={k}>{TIPO_LABEL[k]}</option>
                ))}
              </select>
            </div>
          </div>

          {/* Valor total */}
          <div>
            <label className="text-xs text-[#5a6b7f] mb-1.5 block">Valor Total do Honorário</label>
            <div className="relative">
              <span className="absolute left-3.5 top-1/2 -translate-y-1/2 text-[#5a6b7f] text-sm">R$</span>
              <input
                type="text"
                placeholder="0,00"
                value={valorTotal}
                onChange={e => setValorTotal(e.target.value)}
                className="w-full rounded-xl border border-[#21262d] bg-[#0C111D] text-white text-sm pl-9 pr-3.5 py-2.5 placeholder-[#3d4a58] focus:outline-none focus:border-[#00FFA755] transition-colors tabular-nums"
              />
            </div>
          </div>

          {/* Parcelas */}
          <div>
            <div className="flex items-center justify-between mb-2.5">
              <label className="text-xs text-[#5a6b7f]">Cronograma de Parcelas</label>
              {/* Fechamento indicator */}
              {vTotal > 0 && (
                <span
                  className="text-[10px] font-medium px-2 py-0.5 rounded-full"
                  style={fechado
                    ? { color: '#00FFA7', backgroundColor: '#00FFA718', border: '1px solid #00FFA728' }
                    : { color: '#ef4444', backgroundColor: '#ef444418', border: '1px solid #ef444428' }
                  }
                >
                  {fechado
                    ? `✓ Fechado — ${fmtBRL(totalParcelas)}`
                    : `Diferença: ${fmtBRL(Math.abs(totalParcelas - vTotal))}`
                  }
                </span>
              )}
            </div>

            <div className="space-y-2">
              {parcelas.map((p, idx) => (
                <div key={idx} className="grid grid-cols-[80px_1fr_1fr_auto] gap-2 items-center">
                  {/* Tipo badge */}
                  <div className="text-xs text-center py-1.5 rounded-lg font-medium"
                    style={p.tipo === 'entrada'
                      ? { color: '#00FFA7', backgroundColor: '#00FFA718', border: '1px solid #00FFA728' }
                      : { color: '#8b949e', backgroundColor: '#21262d' }
                    }
                  >
                    {p.tipo === 'entrada' ? 'Entrada' : `Parcela ${p.numero_parcela}`}
                  </div>
                  {/* Valor */}
                  <div className="relative">
                    <span className="absolute left-3 top-1/2 -translate-y-1/2 text-[#5a6b7f] text-xs">R$</span>
                    <input
                      type="text"
                      placeholder="0,00"
                      value={p.valor_parcela}
                      onChange={e => updateParcela(idx, 'valor_parcela', e.target.value)}
                      className="w-full rounded-lg border border-[#21262d] bg-[#0C111D] text-white text-xs pl-7 pr-2.5 py-2 placeholder-[#3d4a58] focus:outline-none focus:border-[#00FFA755] transition-colors tabular-nums"
                    />
                  </div>
                  {/* Vencimento */}
                  <input
                    type="date"
                    value={p.data_vencimento}
                    onChange={e => updateParcela(idx, 'data_vencimento', e.target.value)}
                    className="rounded-lg border border-[#21262d] bg-[#0C111D] text-white text-xs px-2.5 py-2 focus:outline-none focus:border-[#00FFA755] transition-colors"
                  />
                  {/* Remove (só parcelas, não entrada) */}
                  {p.tipo !== 'entrada' ? (
                    <button onClick={() => removeParcela(idx)} className="text-[#3d4a58] hover:text-[#ef4444] transition-colors">
                      <X size={13} />
                    </button>
                  ) : <div className="w-5" />}
                </div>
              ))}
            </div>

            <button
              onClick={addParcela}
              className="mt-3 flex items-center gap-1.5 text-xs text-[#00FFA7] hover:text-[#00ffb380] transition-colors"
            >
              <Plus size={12} />
              Adicionar parcela
            </button>
          </div>

          {/* Error */}
          {error && (
            <div className="flex items-center gap-2 text-xs text-[#ef4444] bg-[#ef444410] border border-[#ef444428] rounded-xl px-3.5 py-2.5">
              <AlertCircle size={12} />
              {error}
            </div>
          )}
        </div>

        {/* Footer */}
        <div className="flex items-center justify-end gap-3 px-6 py-4 border-t border-[#21262d]">
          <button onClick={onClose} className="text-sm text-[#5a6b7f] hover:text-[#8b949e] transition-colors px-4 py-2">
            Cancelar
          </button>
          <button
            onClick={handleSave}
            disabled={saving || !fechado}
            className="flex items-center gap-2 text-sm font-medium px-4 py-2 rounded-xl transition-all duration-200"
            style={fechado
              ? { backgroundColor: '#00FFA7', color: '#0C111D' }
              : { backgroundColor: '#21262d', color: '#3d4a58', cursor: 'not-allowed' }
            }
          >
            {saving ? <Loader2 size={13} className="animate-spin" /> : <Check size={13} />}
            Salvar Contrato
          </button>
        </div>
      </div>
    </div>
  )
}

// ---------------------------------------------------------------------------
// ConfirmReceiptModal
// ---------------------------------------------------------------------------

function ConfirmReceiptModal({
  installment,
  onClose,
  onConfirmed,
}: {
  installment: Installment
  onClose: () => void
  onConfirmed: () => void
}) {
  const [dataRecebimento, setDataRecebimento] = useState(new Date().toISOString().slice(0, 10))
  const [nfNumero, setNfNumero] = useState('')
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)

  async function handleConfirm() {
    setSaving(true); setError(null)
    try {
      await api.patch(`/contracts/installments/${installment.id}`, {
        status: 'recebido',
        data_recebimento: dataRecebimento,
        nf_numero: nfNumero || null,
      })
      onConfirmed()
      onClose()
    } catch (e: unknown) {
      setError(e instanceof Error ? e.message : 'Erro ao confirmar recebimento.')
    } finally {
      setSaving(false)
    }
  }

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-4">
      <div className="absolute inset-0 bg-black/70 backdrop-blur-sm" onClick={onClose} />
      <div className="relative w-full max-w-sm rounded-2xl border border-[#21262d] bg-[#161b22] shadow-2xl overflow-hidden">
        <div className="h-px w-full bg-gradient-to-r from-transparent via-[#00FFA744] to-transparent" />
        <div className="px-6 py-5">
          <div className="flex items-center gap-2.5 mb-4">
            <div className="w-8 h-8 rounded-xl bg-[#00FFA718] border border-[#00FFA728] flex items-center justify-center">
              <CheckCircle2 size={14} color="#00FFA7" />
            </div>
            <span className="font-medium text-white">Confirmar Recebimento</span>
          </div>

          <div className="text-sm text-[#8b949e] mb-5">
            {installment.tipo === 'entrada' ? 'Entrada' : `Parcela ${installment.numero_parcela}`} ·{' '}
            <span className="text-white font-medium">{fmtBRL(installment.valor_parcela)}</span> ·{' '}
            venc. {fmtDate(installment.data_vencimento)}
          </div>

          <div className="space-y-3">
            <div>
              <label className="text-xs text-[#5a6b7f] mb-1.5 block">Data de Recebimento</label>
              <input
                type="date"
                value={dataRecebimento}
                onChange={e => setDataRecebimento(e.target.value)}
                className="w-full rounded-xl border border-[#21262d] bg-[#0C111D] text-white text-sm px-3.5 py-2.5 focus:outline-none focus:border-[#00FFA755] transition-colors"
              />
            </div>
            <div>
              <label className="text-xs text-[#5a6b7f] mb-1.5 block">Número NF (opcional)</label>
              <input
                type="text"
                placeholder="Ex: 000123"
                value={nfNumero}
                onChange={e => setNfNumero(e.target.value)}
                className="w-full rounded-xl border border-[#21262d] bg-[#0C111D] text-white text-sm px-3.5 py-2.5 placeholder-[#3d4a58] focus:outline-none focus:border-[#00FFA755] transition-colors"
              />
            </div>
          </div>

          {error && (
            <div className="mt-3 flex items-center gap-2 text-xs text-[#ef4444] bg-[#ef444410] border border-[#ef444428] rounded-xl px-3 py-2">
              <AlertCircle size={12} />{error}
            </div>
          )}

          <div className="flex gap-3 mt-5">
            <button onClick={onClose} className="flex-1 text-sm text-[#5a6b7f] hover:text-[#8b949e] transition-colors py-2.5 rounded-xl border border-[#21262d]">
              Cancelar
            </button>
            <button
              onClick={handleConfirm}
              disabled={saving || !dataRecebimento}
              className="flex-1 flex items-center justify-center gap-2 text-sm font-medium py-2.5 rounded-xl transition-all"
              style={{ backgroundColor: '#00FFA7', color: '#0C111D' }}
            >
              {saving ? <Loader2 size={13} className="animate-spin" /> : <Check size={13} />}
              Confirmar
            </button>
          </div>
        </div>
      </div>
    </div>
  )
}

// ---------------------------------------------------------------------------
// Tabs: Fluxo de Caixa
// ---------------------------------------------------------------------------

function FluxoDeCaixa() {
  const [period, setPeriod] = useState(currentMonth())
  const [data, setData] = useState<CashflowResponse | null>(null)
  const [loading, setLoading] = useState(false)

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const res = await api.get(`/contracts/cashflow?period=${period}`)
      setData(res as CashflowResponse)
    } catch {
      setData(null)
    } finally {
      setLoading(false)
    }
  }, [period])

  useEffect(() => { load() }, [load])

  return (
    <div className="space-y-4">
      <div className="flex items-center gap-3">
        <input
          type="month"
          value={period}
          onChange={e => setPeriod(e.target.value)}
          className="rounded-xl border border-[#21262d] bg-[#161b22] text-white text-sm px-3.5 py-2 focus:outline-none focus:border-[#00FFA755] transition-colors"
        />
        <button onClick={load} className="text-[#5a6b7f] hover:text-[#00FFA7] transition-colors">
          <RefreshCw size={14} className={loading ? 'animate-spin' : ''} />
        </button>
      </div>

      {loading && <div className="space-y-3">{[1,2,3].map(i => <SkeletonCard key={i} />)}</div>}

      {data && !loading && (
        <>
          <div className="grid grid-cols-2 gap-3">
            <StatCard icon={TrendingUp} label="Previsto no período" value={fmtBRL(data.total_previsto)} color="#00FFA7" />
            <StatCard icon={AlertTriangle} label="Em atraso" value={fmtBRL(data.total_atrasado)} color="#ef4444" />
          </div>

          <div className="rounded-2xl border border-[#21262d] bg-[#161b22] overflow-hidden">
            <table className="w-full text-xs">
              <thead>
                <tr className="text-[#5a6b7f] border-b border-[#21262d]">
                  <th className="text-left px-5 py-3 font-medium">Parcela</th>
                  <th className="text-right px-4 py-3 font-medium">Valor</th>
                  <th className="text-left px-4 py-3 font-medium">Vencimento</th>
                  <th className="text-left px-5 py-3 font-medium">Status</th>
                </tr>
              </thead>
              <tbody>
                {data.parcelas.map(p => {
                  const sc = STATUS_COLOR[p.status_efetivo]
                  return (
                    <tr key={p.id} className="border-b border-[#1a1f27] hover:bg-[#1a1f27] transition-colors">
                      <td className="px-5 py-2.5 text-[#8b949e]">#{p.contract_id} · {p.tipo === 'entrada' ? 'Entrada' : `Parcela ${p.numero_parcela}`}</td>
                      <td className="px-4 py-2.5 text-right text-white font-medium tabular-nums">{fmtBRL(p.valor_parcela)}</td>
                      <td className="px-4 py-2.5 text-[#8b949e]">{fmtDate(p.data_vencimento)}</td>
                      <td className="px-5 py-2.5">
                        <span className="px-1.5 py-0.5 rounded text-[10px] font-medium"
                          style={{ color: sc, backgroundColor: `${sc}18` }}>
                          {STATUS_LABEL[p.status_efetivo]}
                        </span>
                      </td>
                    </tr>
                  )
                })}
                {data.parcelas.length === 0 && (
                  <tr><td colSpan={4} className="px-5 py-8 text-center text-[#5a6b7f]">Nenhuma parcela no período</td></tr>
                )}
              </tbody>
            </table>
          </div>

          <div className="text-[10px] text-[#3d4a58]">
            Verificado em {data.proveniencia.data_verificacao} · {data.proveniencia.fonte}
          </div>
        </>
      )}
    </div>
  )
}

// ---------------------------------------------------------------------------
// Tabs: Inadimplência
// ---------------------------------------------------------------------------

function Inadimplencia() {
  const [data, setData] = useState<OverdueResponse | null>(null)
  const [loading, setLoading] = useState(true)

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const res = await api.get('/contracts/overdue')
      setData(res as OverdueResponse)
    } catch {
      setData(null)
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => { load() }, [load])

  return (
    <div className="space-y-4">
      <div className="flex items-center justify-between">
        <div className="text-xs text-[#5a6b7f]">Parcelas com vencimento passado sem recebimento confirmado</div>
        <button onClick={load} className="text-[#5a6b7f] hover:text-[#ef4444] transition-colors">
          <RefreshCw size={14} className={loading ? 'animate-spin' : ''} />
        </button>
      </div>

      {loading && <div className="space-y-3">{[1,2,3].map(i => <SkeletonCard key={i} />)}</div>}

      {data && !loading && (
        <>
          {data.count > 0 && (
            <StatCard
              icon={AlertTriangle}
              label={`${data.count} parcela${data.count > 1 ? 's' : ''} em atraso`}
              value={fmtBRL(data.total_atrasado)}
              color="#ef4444"
            />
          )}

          <div className="rounded-2xl border border-[#21262d] bg-[#161b22] overflow-hidden">
            <table className="w-full text-xs">
              <thead>
                <tr className="text-[#5a6b7f] border-b border-[#21262d]">
                  <th className="text-left px-5 py-3 font-medium">Contrato · Parcela</th>
                  <th className="text-right px-4 py-3 font-medium">Valor</th>
                  <th className="text-left px-4 py-3 font-medium">Venceu em</th>
                  <th className="text-right px-5 py-3 font-medium">Atraso</th>
                </tr>
              </thead>
              <tbody>
                {data.parcelas.map(p => (
                  <tr key={p.id} className="border-b border-[#1a1f27] hover:bg-[#1a1f2f] transition-colors">
                    <td className="px-5 py-2.5 text-[#8b949e]">
                      #{p.contract_id} · {p.tipo === 'entrada' ? 'Entrada' : `Parcela ${p.numero_parcela}`}
                    </td>
                    <td className="px-4 py-2.5 text-right text-white font-medium tabular-nums">{fmtBRL(p.valor_parcela)}</td>
                    <td className="px-4 py-2.5 text-[#8b949e]">{fmtDate(p.data_vencimento)}</td>
                    <td className="px-5 py-2.5 text-right">
                      <span className="text-[#ef4444] font-medium">{p.dias_atraso}d</span>
                    </td>
                  </tr>
                ))}
                {data.parcelas.length === 0 && (
                  <tr>
                    <td colSpan={4} className="px-5 py-10 text-center">
                      <div className="flex flex-col items-center gap-2">
                        <CheckCircle2 size={20} color="#00FFA7" />
                        <span className="text-[#5a6b7f]">Nenhuma parcela em atraso</span>
                      </div>
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>

          {data.count > 0 && (
            <div className="text-[10px] text-[#3d4a58]">
              Verificado em {data.proveniencia.data_verificacao} · {data.proveniencia.fonte}
            </div>
          )}
        </>
      )}
    </div>
  )
}

// ---------------------------------------------------------------------------
// Tabs: Fila NF
// ---------------------------------------------------------------------------

function FilaNF() {
  const [data, setData] = useState<NfPendingResponse | null>(null)
  const [loading, setLoading] = useState(true)

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const res = await api.get('/contracts/nf-pending')
      setData(res as NfPendingResponse)
    } catch {
      setData(null)
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => { load() }, [load])

  return (
    <div className="space-y-4">
      <div className="flex items-center justify-between">
        <div className="text-xs text-[#5a6b7f]">Honorários recebidos sem NFS-e emitida</div>
        <button onClick={load} className="text-[#5a6b7f] hover:text-[#00FFA7] transition-colors">
          <RefreshCw size={14} className={loading ? 'animate-spin' : ''} />
        </button>
      </div>

      {loading && <div className="space-y-3">{[1,2].map(i => <SkeletonCard key={i} />)}</div>}

      {data && !loading && (
        <>
          {data.count > 0 && (
            <StatCard
              icon={Receipt}
              label={`${data.count} NFS-e${data.count > 1 ? 's' : ''} pendente${data.count > 1 ? 's' : ''}`}
              value={fmtBRL(data.total_base_tributavel)}
              color="#f59e0b"
              sub="base tributável total"
            />
          )}

          <div className="rounded-2xl border border-[#21262d] bg-[#161b22] overflow-hidden">
            <table className="w-full text-xs">
              <thead>
                <tr className="text-[#5a6b7f] border-b border-[#21262d]">
                  <th className="text-left px-5 py-3 font-medium">Contrato · Parcela</th>
                  <th className="text-right px-4 py-3 font-medium">Valor</th>
                  <th className="text-right px-4 py-3 font-medium">Base NFS-e</th>
                  <th className="text-left px-5 py-3 font-medium">Recebido em</th>
                </tr>
              </thead>
              <tbody>
                {data.parcelas.map(p => (
                  <tr key={p.id} className="border-b border-[#1a1f27] hover:bg-[#1a1f27] transition-colors">
                    <td className="px-5 py-2.5 text-[#8b949e]">
                      #{p.contract_id} · {p.tipo === 'entrada' ? 'Entrada' : `Parcela ${p.numero_parcela}`}
                    </td>
                    <td className="px-4 py-2.5 text-right text-white font-medium tabular-nums">{fmtBRL(p.valor_parcela)}</td>
                    <td className="px-4 py-2.5 text-right tabular-nums" style={{ color: '#f59e0b' }}>{fmtBRL(p.base_tributavel)}</td>
                    <td className="px-5 py-2.5 text-[#8b949e]">{fmtDate(p.data_recebimento)}</td>
                  </tr>
                ))}
                {data.parcelas.length === 0 && (
                  <tr>
                    <td colSpan={4} className="px-5 py-10 text-center">
                      <div className="flex flex-col items-center gap-2">
                        <XCircle size={20} color="#5a6b7f" />
                        <span className="text-[#5a6b7f]">Nenhuma NFS-e pendente</span>
                      </div>
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>

          {data.count > 0 && (
            <div className="text-[10px] text-[#3d4a58]">
              Verificado em {data.proveniencia.data_verificacao} · {data.proveniencia.fonte}
            </div>
          )}
        </>
      )}
    </div>
  )
}

// ---------------------------------------------------------------------------
// Main Page
// ---------------------------------------------------------------------------

type Tab = 'contratos' | 'cashflow' | 'inadimplencia' | 'nf'

const TABS: { id: Tab; label: string; icon: React.ComponentType<{ size?: number }> }[] = [
  { id: 'contratos', label: 'Contratos', icon: FileText },
  { id: 'cashflow', label: 'Fluxo de Caixa', icon: TrendingUp },
  { id: 'inadimplencia', label: 'Inadimplência', icon: AlertTriangle },
  { id: 'nf', label: 'Fila NF', icon: Receipt },
]

export default function ContratosPage() {
  const [tab, setTab] = useState<Tab>('contratos')
  const [contracts, setContracts] = useState<Contract[]>([])
  const [loading, setLoading] = useState(true)
  const [showModal, setShowModal] = useState(false)
  const [expandedIds, setExpandedIds] = useState<Set<number>>(new Set())
  const [confirmingInst, setConfirmingInst] = useState<Installment | null>(null)
  const [summary, setSummary] = useState<SummaryResponse | null>(null)

  const loadContracts = useCallback(async () => {
    setLoading(true)
    try {
      const [res, sum] = await Promise.all([
        api.get('/contracts?limit=50') as Promise<{ contracts: Contract[] }>,
        api.get(`/contracts/summary?month=${currentMonth()}`) as Promise<SummaryResponse>,
      ])
      setContracts(res.contracts ?? [])
      setSummary(sum)
    } catch {
      setContracts([])
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => { loadContracts() }, [loadContracts])

  function toggleExpand(id: number) {
    setExpandedIds(prev => {
      const next = new Set(prev)
      next.has(id) ? next.delete(id) : next.add(id)
      return next
    })
  }

  return (
    <div className="max-w-4xl mx-auto">
      {/* Page header */}
      <div className="flex items-center justify-between mb-6">
        <div>
          <div className="flex items-center gap-2.5">
            <div className="w-8 h-8 rounded-xl bg-[#00FFA718] border border-[#00FFA728] flex items-center justify-center">
              <Banknote size={15} color="#00FFA7" />
            </div>
            <h1 className="text-lg font-semibold text-white">Contratos e Honorários</h1>
          </div>
          <p className="text-xs text-[#5a6b7f] mt-1 ml-10">
            CONTROLLER_LI · PG controller_li
          </p>
        </div>

        <button
          onClick={loadContracts}
          className="text-[#5a6b7f] hover:text-[#00FFA7] transition-colors p-1.5"
        >
          <RefreshCw size={14} className={loading ? 'animate-spin' : ''} />
        </button>
      </div>

      {/* Summary stats */}
      {summary && (
        <div className="grid grid-cols-2 lg:grid-cols-4 gap-3 mb-6">
          <StatCard icon={Banknote} label="Recebido no mês" value={fmtBRL(summary.honorarios_recebidos)} color="#00FFA7" />
          <StatCard icon={Clock} label="Previsto no mês" value={fmtBRL(summary.honorarios_previstos)} color="#60a5fa" />
          <StatCard icon={AlertTriangle} label="A repassar" value={fmtBRL(summary.total_a_repassar)} color="#f59e0b" />
          <StatCard icon={Receipt} label="NFS-e pendentes" value={String(summary.nfs_pendentes)} color="#a78bfa" sub="emissões na fila" />
        </div>
      )}

      {/* Tabs */}
      <div className="flex items-center gap-1 mb-5 border-b border-[#21262d] pb-0">
        {TABS.map(t => {
          const active = tab === t.id
          const Icon = t.icon
          return (
            <button
              key={t.id}
              onClick={() => setTab(t.id)}
              className="flex items-center gap-1.5 text-xs font-medium px-3.5 py-2.5 -mb-px border-b-2 transition-all duration-200"
              style={active
                ? { color: '#00FFA7', borderBottomColor: '#00FFA7' }
                : { color: '#5a6b7f', borderBottomColor: 'transparent' }
              }
            >
              <Icon size={12} />
              {t.label}
            </button>
          )
        })}
      </div>

      {/* Tab content */}
      {tab === 'contratos' && (
        <div className="space-y-3">
          {/* New contract button */}
          <div className="flex justify-end">
            <button
              onClick={() => setShowModal(true)}
              className="flex items-center gap-2 text-sm font-medium px-4 py-2 rounded-xl transition-all duration-200"
              style={{ backgroundColor: '#00FFA7', color: '#0C111D' }}
            >
              <Plus size={13} />
              Novo Contrato
            </button>
          </div>

          {/* Loading */}
          {loading && [1, 2, 3].map(i => <SkeletonCard key={i} />)}

          {/* Empty */}
          {!loading && contracts.length === 0 && (
            <div className="flex flex-col items-center gap-3 py-16 text-center">
              <div className="w-12 h-12 rounded-2xl bg-[#161b22] border border-[#21262d] flex items-center justify-center">
                <FileText size={20} color="#3d4a58" />
              </div>
              <div>
                <div className="text-sm text-[#5a6b7f]">Nenhum contrato cadastrado</div>
                <div className="text-xs text-[#3d4a58] mt-0.5">Clique em "Novo Contrato" para começar</div>
              </div>
            </div>
          )}

          {/* Contract list */}
          {!loading && contracts.map(c => (
            <ContractCard
              key={c.id}
              contract={c}
              expanded={expandedIds.has(c.id)}
              onExpand={() => toggleExpand(c.id)}
              onConfirmReceipt={setConfirmingInst}
            />
          ))}
        </div>
      )}

      {tab === 'cashflow' && <FluxoDeCaixa />}
      {tab === 'inadimplencia' && <Inadimplencia />}
      {tab === 'nf' && <FilaNF />}

      {/* Modals */}
      {showModal && (
        <NovoContratoModal
          onClose={() => setShowModal(false)}
          onSaved={loadContracts}
        />
      )}

      {confirmingInst && (
        <ConfirmReceiptModal
          installment={confirmingInst}
          onClose={() => setConfirmingInst(null)}
          onConfirmed={loadContracts}
        />
      )}
    </div>
  )
}
