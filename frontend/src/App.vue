<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'

type Claim = { text: string; evidence: string[] }
type Paper = { id: string; title: string; year: number | null; full_text: string; full_text_note: string; sources: { provider: string; url: string }[] }
type Experiment = { group: string; conditions: Record<string, string>; metric: string; value: string; unit: string; evidence: string[] }
type PaperAnalysis = { paper_id: string; title: string; approved: boolean; analysis: { background: string; methods: string; claims: Claim[]; experiments: Experiment[]; limitations: string[] } }
type Coverage = { source: string; query: string; count?: number; error?: string }
type Audit = { phase: string; paper_id?: string; attempt: number; approved: boolean; issues: { reason: string; evidence: string[]; target: string }[] }
type Study = { id: string; status: string; created: string; request: { question: string; paper_ids: string[]; providers: string[] }; result?: {
  plan?: { questions: string[]; queries: string[]; inclusion: string[] }; papers?: Paper[]; coverage?: Coverage[]; paper_analyses?: PaperAnalysis[];
  comparison?: { rows: { topic: string; findings: Claim[]; comparability: string }[] }; gaps?: { scope: string; findings: Claim[] };
  report?: { title: string; scope: string; conclusions: Claim[]; limitations: string[] }; audit_log?: Audit[]; retrieval?: string; error?: string
} }
type Evidence = { id: string; paper_id: string; page: number; section: string; kind: string; text: string }
type EventItem = { id: number; step: string; message: string; created: string }

const papers = ref<Paper[]>([])
const history = ref<Study[]>([])
const study = ref<Study | null>(null)
const selected = ref<string[]>([])
const providers = ref<string[]>([])
const question = ref('')
const yearFrom = ref('')
const yearTo = ref('')
const error = ref('')
const configured = ref<boolean | null>(null)
const busy = ref(false)
const uploading = ref(false)
const events = ref<EventItem[]>([])
const tab = ref('过程')
const evidence = ref<Evidence | null>(null)
const upload = ref<HTMLInputElement | null>(null)
const sourceNames: Record<string, string> = { openalex: 'OpenAlex', sciencedirect: 'ScienceDirect', cnki: '中国知网', upload: '本地导入', 'sciencedirect-browser': 'ScienceDirect 网页' }
const statuses: Record<string, string> = { queued: '排队中', running: '研究中', approved: '审核通过', review_failed: '审核未通过', needs_full_text: '需要全文', error: '执行失败', cancelled: '已取消', interrupted: '已中断' }
const fullText: Record<string, string> = { indexed: '全文已索引', unavailable: '仅元数据', needs_ocr: '需要 OCR', failed: '解析失败', available: '全文可用' }
const tabs = ['过程', '单篇', '比较', '综合报告', '审核']
const active = computed(() => ['queued', 'running'].includes(study.value?.status ?? ''))
const result = computed(() => study.value?.result)
const canStart = computed(() => question.value.trim().length >= 3 && (selected.value.length + providers.value.length > 0) && !busy.value && configured.value !== false)
let stream: EventSource | null = null
let polling: number | undefined
let selectionVersion = 0

async function api<T>(url: string, options?: RequestInit): Promise<T> {
  const response = await fetch(url, options)
  if (!response.ok) {
    const body = await response.json().catch(() => null)
    throw new Error(typeof body?.detail === 'string' ? body.detail : `请求失败（${response.status}）`)
  }
  return response.json() as Promise<T>
}

function showError(value: unknown) {
  error.value = value instanceof Error ? value.message : '操作未完成，请重试。'
}

async function refreshLibrary() {
  const [library, records, health] = await Promise.all([
    api<Paper[]>('/api/papers'), api<Study[]>('/api/studies'), api<{ model_configured: boolean }>('/api/health'),
  ])
  papers.value = library
  history.value = records
  configured.value = health.model_configured
}

function closeStream() {
  stream?.close()
  stream = null
  if (polling !== undefined) window.clearTimeout(polling)
  polling = undefined
}

async function refreshStudy(id: string, version: number) {
  const current = await api<Study>(`/api/studies/${id}`)
  if (version === selectionVersion) study.value = current
}

function connect(id: string, version: number) {
  stream = new EventSource(`/api/studies/${id}/events`)
  stream.onmessage = (event) => {
    if (version !== selectionVersion) return
    const item = JSON.parse(event.data) as EventItem
    if (!events.value.some((entry) => entry.id === item.id)) events.value.push(item)
    void refreshStudy(id, version).catch(() => {})
  }
  stream.addEventListener('done', () => {
    if (version !== selectionVersion) return
    closeStream()
    void Promise.all([refreshStudy(id, version), refreshLibrary()]).catch(showError)
  })
  stream.onerror = () => {
    if (version !== selectionVersion || polling !== undefined) return
    const check = async () => {
      polling = undefined
      if (version !== selectionVersion) return
      try {
        await refreshStudy(id, version)
        if (version !== selectionVersion) return
        if (!active.value) {
          closeStream()
          await refreshLibrary()
          return
        }
      } catch { /* EventSource will also retry the connection. */ }
      polling = window.setTimeout(check, 2500)
    }
    polling = window.setTimeout(check, 2500)
  }
}

async function openStudy(id: string) {
  const version = ++selectionVersion
  closeStream()
  events.value = []
  tab.value = '过程'
  try {
    await refreshStudy(id, version)
    if (version === selectionVersion) connect(id, version)
  } catch (e) { showError(e) }
}

async function start() {
  if (!canStart.value) return
  busy.value = true
  error.value = ''
  try {
    const created = await api<Study>('/api/studies', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({
      question: question.value.trim(), paper_ids: selected.value, providers: providers.value,
      year_from: yearFrom.value ? Number(yearFrom.value) : null, year_to: yearTo.value ? Number(yearTo.value) : null,
    }) })
    history.value = [created, ...history.value]
    await openStudy(created.id)
  } catch (e) { showError(e) } finally { busy.value = false }
}

async function importPapers(event: Event) {
  const input = event.target as HTMLInputElement
  const files = Array.from(input.files ?? [])
  input.value = ''
  uploading.value = true
  error.value = ''
  const failures: string[] = []
  for (const file of files) {
    try {
      const body = new FormData()
      body.append('file', file)
      const paper = await api<Paper>('/api/papers', { method: 'POST', body })
      papers.value = [paper, ...papers.value.filter((item) => item.id !== paper.id)]
      if (paper.full_text === 'indexed' && !selected.value.includes(paper.id) && selected.value.length < 12) selected.value.push(paper.id)
    } catch (e) { failures.push(`${file.name} · ${e instanceof Error ? e.message : '导入失败'}`) }
  }
  error.value = failures.join('\n')
  uploading.value = false
}

async function cancel() {
  if (!study.value) return
  try { await api(`/api/studies/${study.value.id}/cancel`, { method: 'POST' }) } catch (e) { showError(e) }
}

async function openEvidence(id: string) {
  try {
    const paperId = id.split(':')[0]
    const items = await api<Evidence[]>(`/api/papers/${encodeURIComponent(paperId)}/evidence`)
    const item = items.find((fragment) => fragment.id === id)
    if (!item) throw new Error('未找到该条原文证据。')
    evidence.value = item
  } catch (e) { showError(e) }
}

function reuse() {
  if (!study.value) return
  question.value = study.value.request.question
  selected.value = [...study.value.request.paper_ids]
  providers.value = [...study.value.request.providers]
}

function downloadReport() {
  const report = result.value?.report
  if (!report || !study.value) return
  const body = [`# ${report.title}`, `审核状态：${statuses[study.value.status] ?? study.value.status}`, report.scope,
    '## 综合结论', ...report.conclusions.map((claim) => `- ${claim.text} [${claim.evidence.join(', ')}]`),
    '## 局限', ...report.limitations.map((item) => `- ${item}`),
    '## 论文来源', ...(result.value?.papers ?? []).map((item) => `- ${item.id} ${item.title} ${item.sources.map((source) => source.url).filter(Boolean).join(' ')}`)].join('\n\n')
  const url = URL.createObjectURL(new Blob([body], { type: 'text/markdown;charset=utf-8' }))
  const link = document.createElement('a')
  link.href = url
  link.download = `researchpilot-${study.value.id}.md`
  link.click()
  window.setTimeout(() => URL.revokeObjectURL(url), 500)
}

onMounted(async () => {
  try { await refreshLibrary() } catch (e) { showError(e) }
})
onUnmounted(closeStream)
</script>

<template>
  <div class="layout">
    <aside class="sidebar">
      <a class="wordmark" href="/"><span class="brand-mark" aria-hidden="true">R</span><span>ResearchPilot</span></a>
      <div class="sidebar-content">
        <h2>研究记录</h2>
        <div v-if="!history.length" class="muted">暂无研究记录</div>
        <button v-for="entry in history" :key="entry.id" class="history" :class="{ selected: study?.id === entry.id }" @click="openStudy(entry.id)">
          <span>{{ entry.request.question }}</span><small>{{ statuses[entry.status] ?? entry.status }}</small>
        </button>
      </div>
      <div class="sidebar-foot"><span class="dot" :class="{ ready: configured }"></span>{{ configured ? '模型已配置' : '等待模型配置' }}</div>
    </aside>

    <main>
      <header class="top"><div><p class="eyebrow">文献研究</p><h1>科研工作台</h1></div><div class="local-label">本地工作区</div></header>
      <div v-if="error" class="notice" role="alert">{{ error }}<button aria-label="关闭提示" @click="error = ''">×</button></div>
      <div class="panels">
        <section class="panel task-panel">
          <div class="panel-heading"><h2>新建研究</h2></div>
          <form @submit.prevent="start">
            <label for="question">研究问题</label>
            <textarea id="question" v-model="question" rows="3" maxlength="4000" placeholder="例如：不同 pH 条件下，电絮凝去除腐殖酸的效果有何差异？"></textarea>
            <div class="fields"><label>起始年份<input v-model="yearFrom" type="number" min="1500" max="2100" placeholder="不限" /></label><label>结束年份<input v-model="yearTo" type="number" min="1500" max="2100" placeholder="不限" /></label></div>
            <fieldset><legend>外部文献来源</legend><label v-for="provider in ['openalex', 'sciencedirect', 'cnki']" :key="provider" class="check"><input v-model="providers" :value="provider" type="checkbox" />{{ sourceNames[provider] }}</label></fieldset>
            <div class="form-foot"><button type="submit" class="primary" :disabled="!canStart">{{ busy ? '正在提交…' : '开始研究' }}</button><span v-if="configured === false" class="muted">请先配置模型</span></div>
          </form>
        </section>
        <section class="panel library-panel">
          <div class="panel-heading"><div><h2>论文库</h2><p class="muted">已选 {{ selected.length }} 篇</p></div><button class="outline" :disabled="uploading" @click="upload?.click()">{{ uploading ? '导入中…' : '导入 PDF' }}</button></div>
          <input ref="upload" type="file" accept=".pdf,application/pdf" multiple hidden @change="importPapers" />
          <div v-if="!papers.length" class="empty">导入已有的 PDF，或通过文献来源检索。</div>
          <div v-else class="library-list">
            <label v-for="paper in papers" :key="paper.id" class="paper-item">
              <input v-model="selected" :value="paper.id" type="checkbox" :disabled="paper.full_text !== 'indexed' || (selected.length >= 12 && !selected.includes(paper.id))" />
              <span><strong>{{ paper.title }}</strong><small>{{ [paper.year, fullText[paper.full_text], paper.full_text_note].filter(Boolean).join(' · ') }}</small></span>
            </label>
          </div>
        </section>
      </div>

      <section v-if="study" class="panel workspace">
        <div class="panel-heading"><div><p class="eyebrow">当前研究</p><h2>{{ study.request.question }}</h2></div><div class="actions"><span class="status" :class="study.status">{{ statuses[study.status] ?? study.status }}</span><button v-if="active" class="outline" @click="cancel">取消</button><button v-else class="outline" @click="reuse">复用条件</button></div></div>
        <nav class="tabs" aria-label="研究成果"><button v-for="item in tabs" :key="item" :class="{ current: tab === item }" :aria-pressed="tab === item" @click="tab = item">{{ item }}</button></nav>
        <div class="tab-content">
          <template v-if="tab === '过程'">
            <div v-if="result?.error" class="notice">{{ result.error }}</div>
            <div v-if="result?.plan" class="result-block"><h3>研究计划</h3><ul><li v-for="item in result.plan.questions" :key="item">{{ item }}</li></ul></div>
            <div v-if="result?.coverage?.length" class="result-block"><h3>检索覆盖</h3><div v-for="(row, index) in result.coverage" :key="index" class="result-line"><span>{{ sourceNames[row.source] ?? row.source }} · {{ row.query }}</span><span>{{ row.error ?? `${row.count} 条` }}</span></div></div>
            <div v-if="result?.papers?.length" class="result-block"><h3>文献清单</h3><div v-for="paper in result.papers" :key="paper.id" class="result-line"><span>{{ paper.title }} <a v-if="paper.sources[0]?.url" :href="paper.sources[0].url" target="_blank" rel="noopener noreferrer">来源</a></span><span>{{ fullText[paper.full_text] ?? paper.full_text }}</span></div></div>
            <h3>执行日志</h3><ol class="timeline"><li v-for="event in events" :key="event.id"><time>{{ new Date(event.created).toLocaleTimeString('zh-CN') }}</time><span>{{ event.message }}</span></li></ol><p v-if="!events.length" class="muted">正在加载执行日志。</p>
          </template>
          <template v-else-if="tab === '单篇'">
            <p v-if="!result?.paper_analyses?.length" class="empty">暂无单篇分析。</p>
            <article v-for="entry in result?.paper_analyses ?? []" :key="entry.paper_id" class="result-block">
              <div class="result-line"><h3>{{ entry.title }}</h3><span class="status" :class="entry.approved ? 'approved' : 'review_failed'">{{ entry.approved ? '审核通过' : '审核未通过' }}</span></div>
              <p>{{ entry.analysis.background }}</p><p>{{ entry.analysis.methods }}</p>
              <ul><li v-for="(claim, index) in entry.analysis.claims" :key="index">{{ claim.text }} <button v-for="id in claim.evidence" :key="id" class="citation" @click="openEvidence(id)">证据 {{ id.split(':').at(-1) }}</button></li></ul>
              <div v-if="entry.analysis.experiments.length" class="scroll-table"><table><thead><tr><th>实验组</th><th>条件</th><th>指标</th><th>结果</th><th>原文</th></tr></thead><tbody><tr v-for="(row, index) in entry.analysis.experiments" :key="index"><td>{{ row.group }}</td><td>{{ Object.entries(row.conditions).map(([k, v]) => `${k} ${v}`).join(' · ') || '未提取' }}</td><td>{{ row.metric }}</td><td>{{ row.value }} {{ row.unit }}</td><td><button v-for="id in row.evidence" :key="id" class="citation" @click="openEvidence(id)">证据 {{ id.split(':').at(-1) }}</button></td></tr></tbody></table></div>
              <p v-if="entry.analysis.limitations.length" class="muted">局限 · {{ entry.analysis.limitations.join('；') }}</p>
            </article>
          </template>
          <template v-else-if="tab === '比较'">
            <p v-if="!result?.comparison" class="empty">暂无比较结果。</p>
            <div v-else class="scroll-table"><table><thead><tr><th>比较维度</th><th>发现与证据</th><th>可比性</th></tr></thead><tbody><tr v-for="(row, index) in result.comparison.rows" :key="index"><td>{{ row.topic }}</td><td><p v-for="(claim, claimIndex) in row.findings" :key="claimIndex">{{ claim.text }} <button v-for="id in claim.evidence" :key="id" class="citation" @click="openEvidence(id)">原文</button></p></td><td>{{ row.comparability }}</td></tr></tbody></table></div>
            <div v-if="result?.gaps" class="result-block"><h3>研究不足</h3><p class="muted">{{ result.gaps.scope }}</p><ul><li v-for="(claim, index) in result.gaps.findings" :key="index">{{ claim.text }} <button v-for="id in claim.evidence" :key="id" class="citation" @click="openEvidence(id)">原文</button></li></ul></div>
          </template>
          <template v-else-if="tab === '综合报告'">
            <p v-if="!result?.report" class="empty">暂无综合报告。</p>
            <article v-else><div class="result-line"><h3>{{ result.report.title }}</h3><button class="outline" @click="downloadReport">导出 Markdown</button></div><p>{{ result.report.scope }}</p><ul><li v-for="(claim, index) in result.report.conclusions" :key="index">{{ claim.text }} <button v-for="id in claim.evidence" :key="id" class="citation" @click="openEvidence(id)">原文</button></li></ul><h3>研究局限</h3><ul><li v-for="item in result.report.limitations" :key="item">{{ item }}</li></ul></article>
          </template>
          <template v-else>
            <p v-if="!result?.audit_log?.length" class="empty">暂无审核记录。</p>
            <article v-for="(audit, index) in result?.audit_log ?? []" :key="index" class="result-block"><div class="result-line"><h3>{{ audit.phase === 'paper' ? (result?.papers?.find((paper) => paper.id === audit.paper_id)?.title ?? '单篇分析') : '综合报告' }} · 第 {{ audit.attempt }} 次审核</h3><span class="status" :class="audit.approved ? 'approved' : 'review_failed'">{{ audit.approved ? '通过' : '退回' }}</span></div><ul v-if="audit.issues.length"><li v-for="(issue, issueIndex) in audit.issues" :key="issueIndex">{{ issue.reason }} <button v-for="id in issue.evidence" :key="id" class="citation" @click="openEvidence(id)">原文</button></li></ul></article>
          </template>
        </div>
      </section>
      <section v-else class="empty-workspace"><h2>研究成果</h2><p>提交研究后，在此查看执行过程、论文分析、比较矩阵和审核记录。</p></section>
    </main>

    <div v-if="evidence" class="backdrop" @click.self="evidence = null" @keydown.esc="evidence = null">
      <section class="evidence-panel" role="dialog" aria-modal="true" aria-label="论文原文证据">
        <div class="panel-heading"><div><p class="eyebrow">原文证据</p><h2>第 {{ evidence.page }} 页 · {{ evidence.section }}</h2></div><button class="outline" autofocus @click="evidence = null">关闭</button></div>
        <pre>{{ evidence.text }}</pre><a :href="`/api/papers/${encodeURIComponent(evidence.paper_id)}/pdf#page=${evidence.page}`" target="_blank" rel="noopener noreferrer">打开原始 PDF ↗</a>
      </section>
    </div>
  </div>
</template>
