<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import MCPManagement from './MCPManagement.vue'
import APIManagement from './APIManagement.vue'
import ParserManagement from './ParserManagement.vue'
import ServiceManagement from './ServiceManagement.vue'
import PaperInspector from './PaperInspector.vue'
import StudyActivity from './StudyActivity.vue'
import SystemReadiness from './SystemReadiness.vue'

const props = defineProps<{ section: string; studyId?: string; paperId?: string }>()
const emit = defineEmits<{ navigate: [page: string, id?: string] }>()

type Claim = { text: string; evidence: string[] }
type SourceState = { ready: boolean; state: string; message: string; mode: string }
type DraftVersion = { id: string; created: string; content: string; status: string }
type Paper = { abstract?: string; doi?: string; authors?: string[]; full_text_format?: string; id: string; title: string; year: number | null; full_text: string; full_text_note: string; sources: { provider: string; url: string }[] }
type Experiment = { group: string; conditions: Record<string, string>; metric: string; value: string; unit: string; evidence: string[] }
type PaperAnalysis = { report?: { title: string; scope: string; conclusions: Claim[]; limitations: string[] }; paper_id: string; title: string; approved: boolean; analysis: { background: string; methods: string; claims: Claim[]; experiments: Experiment[]; limitations: string[] } }
type Coverage = { source: string; query: string; count?: number; relevant_count?: number; error?: string }
type Health = { model_configured: boolean; model_name: string; model_host: string; embedding_configured: boolean; reranker_configured?: boolean; reranker?: {model:string;host:string;revision:string}|null; connection_version: number; source_modes: Record<string, string> }
type Audit = { phase: string; paper_id?: string; cycle?: number; attempt: number; approved: boolean; issues: { reason: string; evidence: string[]; target: string }[] }
type Study = { id: string; status: string; created: string; request: { question: string; paper_ids: string[]; providers: string[] }; result?: {
  recommended_paper_ids?: string[]; included_paper_ids?: string[]; screening?: Record<string, { recommended: boolean; reason: string }>;
  plan?: { questions: string[]; queries: string[]; inclusion: string[];exclusion?:string[];scope?:string }; papers?: Paper[]; coverage?: Coverage[]; paper_analyses?: PaperAnalysis[];
  comparison?: { rows: { topic: string; findings: Claim[]; comparability: string }[] }; gaps?: { scope: string; findings: Claim[] };
  report?: { title: string; scope: string; conclusions: Claim[]; limitations: string[] }; audit_log?: Audit[]; retrieval?: string; error?: string
} }
type Evidence = { id: string; paper_id: string; page: number | null; locator?: string; section: string; kind: string; text: string; origin?: string; metadata?: { image_url?: string; caption?: string } }
type EventItem = { id: number; step: string; message: string; created: string }

const papers = ref<Paper[]>([])
const history = ref<Study[]>([])
const study = ref<Study | null>(null)
const studyBrowserSources = computed(() => (study.value?.request.providers ?? []).filter(p => ['cnki','sciencedirect_browser'].includes(p)))
const selected = ref<string[]>([])
const stageSelection = ref<string[]>([])
const confirming = ref(false)
const providers = ref<string[]>([])
const sourceStates = ref<Record<string, SourceState>>({})
const sourceBusy = ref<string[]>([])
const draftVersions = ref<DraftVersion[]>([])
const editingReport = ref(false)
const reportText = ref('')
const selectedVersion = ref('')
const draftRequestId=ref('')
const question = ref('')
const yearFrom = ref('')
const yearTo = ref('')
const maxPapers=ref(3),keywords=ref(''),goal=ref(''),scope=ref('')
const accessGrant=ref(''),accessConfirmed=ref(false),authorizing=ref(false),browserConnecting=ref(false)
const accessNotice=ref(''),inspectingPaper=ref(''),librarySearch=ref(''),libraryFilter=ref('all')
const excludedReasons=ref<Record<string,string>>({}),draftSaving=ref(false)
const planEditing=ref(false),planQuestions=ref(''),planQueries=ref(''),planInclusion=ref(''),planExclusion=ref(''),planScope=ref('')
const filteredPapers=computed(()=>papers.value.filter(p=>p.title.toLowerCase().includes(librarySearch.value.toLowerCase())&&(libraryFilter.value==='all'||p.full_text===libraryFilter.value)))
const shownHistory=computed(()=>props.section==='reports'?history.value.filter(s=>s.result?.report || (s as Study&{report_available?:boolean}).report_available):history.value)
const error = ref('')
const configured = ref<boolean | null>(null)
const health = ref<Health | null>(null)
const externalConsent = ref(false)
const modelProvider = ref('deepseek')
const modelUrl = ref('')
const modelName = ref('')
const modelKey = ref('')
const sourceProvider = ref('sciencedirect')
const sourceUrl = ref('')
const sourceTool = ref('')
const sourceToken = ref('')
const connectionBusy = ref(false)
const connectionNotice = ref('')
const busy = ref(false)
const uploading = ref(false)
type Assets = { figures: {image_id: string;image_url: string;page:number;label:string;status:string;error?:string}[]; tables:{table_id:string;page:number;caption:string;header:(string|null)[];rows:(string|null)[][];row_labels?:string[]}[];warnings:string[] }
const assetResults=ref<Record<string,Assets>>({})
const assetBusy=ref('')
const metadataDOI=ref('')
const metadataPreview=ref<Paper|null>(null)
const events = ref<EventItem[]>([])
const tab = ref('过程')
const evidence = ref<Evidence | null>(null)
const upload = ref<HTMLInputElement | null>(null)
const sourceNames: Record<string, string> = { sciencedirect_browser: 'ScienceDirect（浏览器）', paper_mcp: 'Paper Search MCP', openalex: 'OpenAlex', doaj: 'DOAJ', crossref: 'Crossref', sciencedirect: 'ScienceDirect', cnki: '中国知网', upload: '本地导入', 'sciencedirect-browser': 'ScienceDirect 网页' }
const sourceNotes: Record<string, string> = { api: 'API', mcp: '已配置 MCP', browser: '网页试用', unconfigured: '未配置 MCP' }
const statuses: Record<string, string> = { waiting_review: '待确认报告范围', waiting_plan: '待确认计划', waiting_papers: '待确认纳入', waiting_parse: '待选择解析', queued: '排队中', running: '研究中', approved: '审核通过', review_failed: '审核未通过', needs_full_text: '需要全文', no_relevant_papers: '未找到相关文献', sources_unavailable: '文献来源不可用', error: '执行失败', cancelled: '已取消', interrupted: '已中断' }
const fullText: Record<string, string> = { indexed: '全文已索引', unavailable: '仅元数据', needs_ocr: '需要 OCR', failed: '解析失败', available: '全文已保存，待解析' }
const tabs = ['过程', '单篇', '比较', '综合报告', '审核']
const active = computed(() => ['queued', 'running'].includes(study.value?.status ?? ''))
const result = computed(() => study.value?.result)
const submittedQuestion=computed(()=>[question.value.trim(),goal.value&&`研究目标：${goal.value}`,scope.value&&`研究范围：${scope.value}`,keywords.value&&`优先关键词：${keywords.value}`].filter(Boolean).join('\n'))
const startBlockers=computed(()=>[
  ...(!configured.value?['请先配置文本模型API']:[]),
  ...(question.value.trim().length<3?['研究问题至少填写3个字']:[]),
  ...(submittedQuestion.value.length>4000?['研究问题与可选条件合计不能超过4000字']:[]),
  ...(!selected.value.length&&!providers.value.length?['请选择文献来源或本地论文']:[]),
  ...(!accessGrant.value?['请完成本次来源授权确认']:[]),
  ...(!externalConsent.value?['请确认数据发送范围']:[]),
  ...providers.value.filter(p=>!sourceStates.value[p]?.ready).map(p=>`${sourceNames[p]}尚未就绪`),
  ...(yearFrom.value&&yearTo.value&&Number(yearFrom.value)>Number(yearTo.value)?['起始年份不能晚于结束年份']:[])
])
const canStart = computed(() => !startBlockers.value.length&&!busy.value&&!authorizing.value)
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

async function enrichPaper(paper: Paper) {
  assetBusy.value=paper.id
  try { assetResults.value[paper.id]=await api<Assets>(`/api/papers/${paper.id}/enrich`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({analyze_figures:true})}) }
  catch(value){showError(value)} finally {assetBusy.value=''}
}

async function previewMetadata(){
  connectionBusy.value=true
  try { const result=await api<{paper:Paper}>(`/api/sources/sciencedirect/metadata?doi=${encodeURIComponent(metadataDOI.value.trim())}`); metadataPreview.value=result.paper }
  catch(value){showError(value)} finally {connectionBusy.value=false}
}

async function refreshLibrary() {
  const [library, records, currentHealth] = await Promise.all([
    api<Paper[]>('/api/papers'), api<Study[]>('/api/studies'), api<Health>('/api/health'),
  ])
  papers.value = library
  history.value = records
  applyHealth(currentHealth)
  sourceStates.value = await api<Record<string, SourceState>>('/api/sources/status')
}

async function initializeSource(provider: string, recheck = false) {
  accessGrant.value='';accessNotice.value=''
  if (sourceBusy.value.includes(provider)) return
  sourceBusy.value.push(provider)
  try {
    sourceStates.value[provider] = await api<SourceState>('/api/sources/initialize', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ provider, open_login: false }),
    })
  } catch (value) { showError(value) } finally { sourceBusy.value = sourceBusy.value.filter((item) => item !== provider) }
}

async function selectSources(provider: string) {
  accessGrant.value='';accessConfirmed.value=false;accessNotice.value=''
}

async function connectResearchBrowser(){
  await connectBrowserSources(providers.value)
}
async function connectStudyBrowser(){
  await connectBrowserSources(studyBrowserSources.value,true)
}
async function connectBrowserSources(selectedSources:string[],forStudy=false){
  browserConnecting.value=true;error.value='';accessGrant.value=''
  accessNotice.value='请在Chrome官方扩展页面手动选择并授权学术标签页。完成后回到此处检测登录。'
  try{
    const servers=await api<{id:string;config:{enabled:boolean;purpose:string;args:string[]}}[]>('/api/mcp/servers')
    const server=servers.find(s=>s.config.enabled&&s.config.purpose==='browser'&&s.config.args.includes('--extension'))
    if(!server)throw new Error('请先在MCP管理中配置并启用Chrome官方扩展模式。')
    const status=await api<{state:string;providers:string[]}>(`/api/mcp/servers/${server.id}/browser-status`)
    const browserSources=selectedSources.filter(p=>['cnki','sciencedirect_browser'].includes(p))
    const required=browserSources.map(p=>p==='sciencedirect_browser'?'sciencedirect':p)
    if(status.state==='authorized'&&required.some(p=>!status.providers.includes(p)))await api(`/api/mcp/servers/${server.id}/browser-disconnect`,{method:'POST'})
    await api(`/api/mcp/servers/${server.id}/browser-connect`,{method:'POST'})
    for(const p of browserSources)await initializeSource(p,true)
    accessNotice.value=forStudy?'浏览器授权检测完成。确认来源就绪后，点击“改用浏览器获取全文”。':'标签页授权检测完成。请确认各来源登录状态，再确认本次研究授权。'
  }catch(e){showError(e)}finally{browserConnecting.value=false}
}
async function confirmAccess(){
  authorizing.value=true;error.value=''
  try{
    const r=await api<{access_grant:string}>('/api/research-access',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({providers:providers.value,confirmed:accessConfirmed.value,connection_version:health.value?.connection_version})})
    accessGrant.value=r.access_grant;accessNotice.value='本次来源授权已确认（15分钟内有效，提交一次后失效）。'
    sourceStates.value=await api<Record<string,SourceState>>('/api/sources/status')
  }catch(e){accessGrant.value='';showError(e)}finally{authorizing.value=false}
}
function editPlan(){const p=result.value?.plan;if(!p)return;planQuestions.value=p.questions.join('\n');planQueries.value=p.queries.join('\n');planInclusion.value=p.inclusion.join('\n');planExclusion.value=(p.exclusion??[]).join('\n');planScope.value=p.scope??'';planEditing.value=true}
async function savePlan(){if(!study.value)return;confirming.value=true;try{const lines=(s:string)=>s.split('\n').map(x=>x.trim()).filter(Boolean);study.value=await api<Study>(`/api/studies/${study.value.id}/plan`,{method:'PATCH',headers:{'Content-Type':'application/json'},body:JSON.stringify({questions:lines(planQuestions.value),queries:lines(planQueries.value),inclusion:lines(planInclusion.value),exclusion:lines(planExclusion.value),scope:planScope.value})});planEditing.value=false}catch(e){showError(e)}finally{confirming.value=false}}
function selectStudy(id:string){emit('navigate',['tasks','reports'].includes(props.section)?props.section:'project',id)}
function logMessage(event:EventItem){if(!['model_call','model_start'].includes(event.step))return event.message;try{const c=JSON.parse(event.message);if(event.step==='model_start')return `${c.role} 开始调用，等待模型返回。`;return `${c.role} · ${c.ok?'调用成功':'调用失败'} · ${(c.elapsed_ms/1000).toFixed(1)}秒 · Token ${c.usage?.total_tokens??'未返回'}${c.error_kind?' · '+c.error_kind:''}`}catch{return '模型调用记录格式异常'}}

async function beginReportEdit(version?: DraftVersion) {
  if (!study.value || !result.value?.report) return
  const id=study.value.id, context=selectionVersion
  const report = result.value.report
  let versions:DraftVersion[]
  try{versions=await api<DraftVersion[]>(`/api/studies/${id}/report-versions`)}
  catch(value){if(study.value?.id===id&&selectionVersion===context)showError(value);return}
  if(study.value?.id!==id||selectionVersion!==context)return
  draftVersions.value=versions
  draftRequestId.value=''
  reportText.value = version?.content ?? [`# ${report.title}`, report.scope, '## 结论', ...report.conclusions.map((claim) => `${claim.text} [${claim.evidence.join(', ')}]`), '## 局限', ...report.limitations].join('\n\n')
  selectedVersion.value = version?.id ?? ''
  editingReport.value = true
}

async function saveDraft() {
  if (!study.value||draftSaving.value) return
  const id=study.value.id,context=selectionVersion,content=reportText.value
  draftSaving.value=true
  try {
    const version = await api<DraftVersion>(`/api/studies/${id}/report-versions`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ content,request_id:draftRequestId.value||(draftRequestId.value=crypto.randomUUID()) }),
    })
    if(study.value?.id!==id||selectionVersion!==context)return
    draftVersions.value = [version, ...draftVersions.value.filter(v=>v.id!==version.id)]
    selectedVersion.value = reportText.value===content?version.id:''
  } catch (value) {if(study.value?.id===id&&selectionVersion===context)showError(value)} finally {draftSaving.value=false}
}

function exportDraft() {
  const content = '# 人工修订草稿 · 待重新核查\n\n' + reportText.value
  const url = URL.createObjectURL(new Blob([content], { type: 'text/markdown;charset=utf-8' }))
  const link = document.createElement('a'); link.href = url; link.download = `researchpilot-${study.value?.id}-draft.md`; link.click()
  window.setTimeout(() => URL.revokeObjectURL(url), 500)
}

function applyHealth(next: Health) {
  if (health.value?.connection_version !== next.connection_version || health.value?.reranker?.revision !== next.reranker?.revision) {externalConsent.value = false;accessGrant.value='';accessConfirmed.value=false}
  configured.value = next.model_configured
  health.value = next
  providers.value = providers.value.filter((provider) => next.source_modes[provider] !== 'unconfigured')
}

async function updateConnection(kind: 'model' | 'source') {
  connectionBusy.value = true
  error.value = ''
  connectionNotice.value = ''
  const body = kind === 'model'
    ? { provider: modelProvider.value, base_url: modelUrl.value, model: modelName.value, api_key: modelKey.value }
    : { provider: sourceProvider.value, url: sourceUrl.value, tool: sourceTool.value, token: sourceToken.value }
  try {
    applyHealth(await api<Health>(`/api/connections/${kind}`, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }))
    modelKey.value = sourceToken.value = ''
    connectionNotice.value = kind === 'model' ? '模型配置已保存。可发送一条示例请求测试。' : '来源配置已保存，下次查询将使用该连接。'
  } catch (e) { showError(e) } finally { connectionBusy.value = false }
}

async function testConnection() {
  connectionBusy.value = true
  error.value = ''
  connectionNotice.value = ''
  try {
    await api('/api/connections/model/test', { method: 'POST' })
    connectionNotice.value = '模型测试通过，服务已返回 JSON。'
  } catch (e) { showError(e) } finally { connectionBusy.value = false }
}

function closeStream() {
  stream?.close()
  stream = null
  if (polling !== undefined) window.clearTimeout(polling)
  polling = undefined
}

async function refreshStudy(id: string, version: number) {
  const current = await api<Study>(`/api/studies/${id}`)
  if (version === selectionVersion) {
    const changed = study.value?.id !== current.id || study.value?.status !== current.status
    study.value = current
    if (changed) {
      stageSelection.value = current.status === 'waiting_papers'
        ? [...(current.result?.recommended_paper_ids ?? [])]
        : (current.result?.papers ?? []).filter((paper) => current.result?.included_paper_ids?.includes(paper.id)
            && ['available', 'indexed', 'needs_ocr', 'failed'].includes(paper.full_text)).map((paper) => paper.id)
    }
  }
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

async function continueStage(action: string, channel = 'auto') {
  if (!study.value || confirming.value) return
  confirming.value = true
  error.value = ''
  try {
    await api(`/api/studies/${study.value.id}/${action}`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ paper_ids: stageSelection.value,exclusion_reasons:excludedReasons.value,...(action==='retry-fulltext'?{channel}:{}) }),
    })
    await openStudy(study.value.id)
  } catch (e) { showError(e) } finally { confirming.value = false }
}

async function openStudy(id: string) {
  const version = ++selectionVersion
  closeStream()
  events.value = []
  tab.value = '过程'
  editingReport.value = false
  draftRequestId.value='';selectedVersion.value='';draftVersions.value=[]
  planEditing.value=false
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
      question: submittedQuestion.value, paper_ids: selected.value, providers: providers.value,
      max_papers:maxPapers.value,access_grant:accessGrant.value,
      year_from: yearFrom.value ? Number(yearFrom.value) : null, year_to: yearTo.value ? Number(yearTo.value) : null,
      external_consent: externalConsent.value, connection_version: health.value?.connection_version, reranker_revision: externalConsent.value ? health.value?.reranker?.revision ?? null : null,
    }) })
    externalConsent.value = false
    accessGrant.value='';accessConfirmed.value=false
    history.value = [created, ...history.value]
    await openStudy(created.id)
    emit('navigate', 'project', created.id)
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
      if (['available', 'indexed', 'needs_ocr', 'failed'].includes(paper.full_text) && !selected.value.includes(paper.id) && selected.value.length < 12) selected.value.push(paper.id)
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
    evidence.value = await api<Evidence>(`/api/evidence/${encodeURIComponent(id)}`)
  } catch (e) { showError(e) }
}

function reuse() {
  if (!study.value) return
  question.value = study.value.request.question
  selected.value = [...study.value.request.paper_ids]
  providers.value = study.value.request.providers.filter((provider) => health.value?.source_modes[provider] !== 'unconfigured')
  externalConsent.value = false
  emit('navigate', 'new')
}

function downloadSingleReport(entry: PaperAnalysis) {
  if (!entry.report || !study.value) return
  const report = entry.report
  const paper = result.value?.papers?.find((item) => item.id === entry.paper_id)
  const body = [`# ${report.title}`, `审核状态：${entry.approved ? '审核通过' : '审核未通过 · 草稿'}`, report.scope,
    '## 单篇结论', ...report.conclusions.map((claim) => `- ${claim.text} [${claim.evidence.join(', ')}]`),
    '## 局限', ...report.limitations.map((item) => `- ${item}`),
    '## 论文来源', `- ${entry.paper_id} ${entry.title} ${paper?.sources.map((source) => source.url).filter(Boolean).join(' ') ?? ''}`].join('\n\n')
  const url = URL.createObjectURL(new Blob([body], { type: 'text/markdown;charset=utf-8' }))
  const link = document.createElement('a')
  link.href = url
  link.download = `researchpilot-${study.value.id}-${entry.paper_id}${entry.approved ? '' : '-draft'}.md`
  link.click()
  window.setTimeout(() => URL.revokeObjectURL(url), 500)
}

function downloadReport() {
  const report = result.value?.report
  if (!report || !study.value) return
  const approvedIds = new Set((result.value?.paper_analyses ?? []).filter((entry) => entry.approved).map((entry) => entry.paper_id))
  const included = (result.value?.papers ?? []).filter((paper) => !result.value?.paper_analyses?.length || approvedIds.has(paper.id))
  const body = [`# ${report.title}`, `审核状态：${statuses[study.value.status] ?? study.value.status}`, report.scope,
    '## 综合结论', ...report.conclusions.map((claim) => `- ${claim.text} [${claim.evidence.join(', ')}]`),
    '## 局限', ...report.limitations.map((item) => `- ${item}`),
    '## 论文来源', ...included.map((item) => `- ${item.id} ${item.title} ${item.sources.map((source) => source.url).filter(Boolean).join(' ')}`)].join('\n\n')
  const url = URL.createObjectURL(new Blob([body], { type: 'text/markdown;charset=utf-8' }))
  const link = document.createElement('a')
  link.href = url
  link.download = `researchpilot-${study.value.id}.md`
  link.click()
  window.setTimeout(() => URL.revokeObjectURL(url), 500)
}

onMounted(async () => {
  try {
    await refreshLibrary()
    if (props.studyId) {
      await openStudy(props.studyId)
      if (props.section === 'reports') tab.value = '综合报告'
    }
  } catch (e) { showError(e) }
})
watch(() => props.studyId, async (id) => {
  if(!id){selectionVersion++;closeStream();study.value=null;events.value=[];return}
  if (id && id !== study.value?.id) await openStudy(id)
  if (props.section === 'reports') tab.value = '综合报告'
})
watch(() => props.section, (section) => {
  if (section === 'reports') tab.value = '综合报告'
  if(section==='new'){accessGrant.value='';accessConfirmed.value=false;externalConsent.value=false;accessNotice.value=''}
})
watch(reportText,()=>{draftRequestId.value='';if(selectedVersion.value&&draftVersions.value.find(v=>v.id===selectedVersion.value)?.content!==reportText.value)selectedVersion.value=''})
watch(providers,()=>{accessGrant.value='';accessConfirmed.value=false},{deep:true})
watch(()=>props.paperId,id=>{if(id)inspectingPaper.value=id},{immediate:true})
onUnmounted(closeStream)
</script>

<template>
  <div class="legacy-workspace">
    <div class="legacy-content">
      <div v-if="['projects', 'tasks', 'reports'].includes(props.section)" class="panel legacy-project-list">
        <div class="panel-heading"><h2>{{ props.section === 'projects' ? '我的项目' : props.section === 'tasks' ? '研究任务' : '研究报告' }}</h2><button class="primary" @click="emit('navigate', 'new')">新建研究</button></div>
        <p v-if="!history.length" class="empty">暂无研究记录。</p>
        <button v-for="entry in shownHistory" :key="entry.id" class="project-record" @click="selectStudy(entry.id)"><span>{{ entry.request.question }}</span><span class="status-pill">{{ statuses[entry.status] ?? entry.status }}</span></button>
      </div>
      <div v-if="error" class="notice" role="alert">{{ error }}<button aria-label="关闭提示" @click="error = ''">×</button></div>
      <section v-if="['api', 'sources'].includes(props.section)" class="panel connection-panel" aria-label="服务设置">
        <p class="muted">文本模型、文献来源及视觉 API 密钥使用 Windows 用户级加密保存，重启后可复用。</p>
        <p v-if="props.section==='api'">当前文本模型：{{health?.model_name||'未配置'}} · {{health?.model_host}} · 密钥{{configured?'已配置（加密）':'未配置'}}。下方表单用于修改配置；测试会实际调用服务。</p>
        <div class="connections">
          <form v-if="props.section === 'api'" @submit.prevent="updateConnection('model')">
            <h2>模型 API</h2>
            <label>服务<select v-model="modelProvider" @change="modelName = ''; modelKey = ''"><option value="deepseek">DeepSeek</option><option value="openai">OpenAI</option><option value="compatible">其他 OpenAI 兼容 API</option></select></label>
            <label v-if="modelProvider === 'compatible'">API Base URL<input v-model="modelUrl" type="url" required placeholder="https://服务地址/v1" /></label>
            <label>模型名<input v-model="modelName" type="text" :required="modelProvider === 'compatible'" :placeholder="modelProvider === 'deepseek' ? 'deepseek-flash' : modelProvider === 'openai' ? 'gpt-4.1-mini' : '服务商提供的模型标识'" /></label>
            <label>模型 API Key<input v-model="modelKey" type="password" autocomplete="off" required /></label>
            <div class="actions"><button class="primary" :disabled="connectionBusy">保存模型</button><button type="button" class="outline" :disabled="!configured || connectionBusy" @click="testConnection">发送测试请求</button></div>
          </form>
          <form v-if="props.section === 'sources'" @submit.prevent="updateConnection('source')">
            <h2>授权文献来源</h2>
            <label>来源<select v-model="sourceProvider" @change="sourceToken = ''"><option value="sciencedirect">ScienceDirect 官方 API</option><option value="openalex">OpenAlex API Key（可选）</option><option value="cnki">中国知网 MCP</option></select></label>
            <template v-if="sourceProvider === 'cnki'">
              <label>MCP 服务地址<input v-model="sourceUrl" type="url" required /></label>
              <label>检索工具名<input v-model="sourceTool" type="text" required /></label>
            </template>
            <label>{{ sourceProvider === 'cnki' ? 'MCP 访问令牌（如需要）' : sourceProvider === 'openalex' ? 'OpenAlex API Key' : 'Elsevier API Key' }}<input v-model="sourceToken" type="password" autocomplete="off" :required="sourceProvider === 'sciencedirect'" /></label>
            <button class="primary" :disabled="connectionBusy">保存来源</button>
          </form>
        </div>
        <p v-if="connectionNotice" class="muted" role="status">{{ connectionNotice }}</p>
        <form v-if="props.section === 'sources'" @submit.prevent="previewMetadata"><h3>Elsevier 元数据查询</h3><p class="muted">通过已配置的 API 查询 DOI。元数据成功不代表拥有全文权限；学校浏览器授权请另行测试。</p><label>论文 DOI<input v-model="metadataDOI" required placeholder="10.1016/…" /></label><button class="outline" :disabled="connectionBusy">查询元数据</button><p v-if="metadataPreview">{{ metadataPreview.title }} · {{ metadataPreview.year ?? '年份未提供' }} · {{ metadataPreview.authors?.join('、') }} · 仅元数据</p></form>
        <APIManagement v-if="props.section === 'api'" />
      </section>
      <section v-if="props.section === 'mcp'" class="panel"><MCPManagement @changed="refreshLibrary().catch(showError)" /></section>
      <section v-if="props.section === 'tools'" class="panel"><ParserManagement /></section>
      <section v-if="props.section === 'services'" class="panel"><ServiceManagement /></section>
      <section v-if="props.section === 'settings'" class="panel"><h2>系统设置</h2><div class="actions"><a href="#/tools">工具管理</a><a href="#/api">API 管理</a><a href="#/mcp">MCP 管理</a><a href="#/services">服务管理</a></div><p class="muted">四个模块分别管理本地解析能力、外部模型、MCP Server 与本地服务；账号和登录资料保持原状。</p></section>
      <SystemReadiness v-if="['new','settings'].includes(props.section)" />
      <div v-if="['new', 'library'].includes(props.section)" class="panels">
        <section v-if="props.section === 'new'" class="panel task-panel">
          <div class="panel-heading"><h2>新建研究</h2></div>
          <form @submit.prevent="start">
            <fieldset><legend>1. 选择本次文献来源并授权登录</legend><p class="muted">每次新研究都需确认来源授权。已有账号登录可复用，不退出账号；浏览器标签页仍由你手动授权。仅用本地论文时无需网站登录。</p><label v-for="(mode, provider) in health?.source_modes ?? {}" :key="provider" class="check"><input v-model="providers" :value="provider" :disabled="mode === 'unconfigured'" type="checkbox" @change="selectSources(String(provider))" />{{ sourceNames[provider] ?? provider }} <small>{{ sourceNotes[mode] }}</small></label></fieldset>
            <div v-for="provider in providers" :key="provider" class="source-initialization"><strong>{{ sourceNames[provider] ?? provider }}</strong><template v-if="health?.source_modes[provider]==='browser'"><p>先打开网站手动登录，再授权Chrome官方扩展使用该学术标签页。</p><a :href="provider==='cnki'?'https://www.cnki.net/':'https://www.sciencedirect.com/'" target="_blank" rel="noopener noreferrer">打开{{sourceNames[provider]}}登录页 ↗</a><button type="button" class="outline" :disabled="browserConnecting" @click="connectResearchBrowser">{{browserConnecting?'等待Chrome手动授权…':'授权浏览器标签页'}}</button></template><p>{{ sourceBusy.includes(provider) ? '正在检测真实连接/登录…' : sourceStates[provider]?.message ?? '尚未检测' }}</p><button class="outline" type="button" :disabled="sourceBusy.includes(provider)||browserConnecting" @click="initializeSource(provider,true)">{{health?.source_modes[provider]==='browser'?'我已登录，检测会话':'测试来源连接'}}</button><span v-if="sourceStates[provider]?.ready" class="status-pill" data-tone="success">当前检测就绪</span></div>
            <div class="access-confirmation"><label class="check"><input v-model="accessConfirmed" type="checkbox" @change="accessGrant=''" />我确认本次研究可使用上述来源，已完成所需授权与登录（或仅使用选定本地论文）。</label><button type="button" class="outline" :disabled="!accessConfirmed||authorizing||browserConnecting||providers.some(p=>!sourceStates[p]?.ready)" @click="confirmAccess">{{authorizing?'检测并确认中…':'确认本次来源授权'}}</button><p v-if="accessNotice" role="status">{{accessNotice}}</p><p v-if="!providers.length&&!selected.length" class="muted">请选择来源，或在下方勾选本地论文。</p></div>
            <h3>2. 填写研究问题</h3>
            <label for="question">研究问题</label>
            <textarea id="question" v-model="question" rows="3" maxlength="4000" placeholder="例如：不同 pH 条件下，电絮凝去除腐殖酸的效果有何差异？"></textarea>
            <div class="fields"><label>起始年份<input v-model="yearFrom" type="number" min="1500" max="2100" placeholder="不限" /></label><label>结束年份<input v-model="yearTo" type="number" min="1500" max="2100" placeholder="不限" /></label></div>
            <label>论文数量上限<input v-model.number="maxPapers" type="number" min="1" max="8" required /></label><details><summary>可选研究目标、范围和关键词</summary><label>研究目标<input v-model="goal" maxlength="500" /></label><label>研究范围<input v-model="scope" maxlength="500" /></label><label>优先关键词<input v-model="keywords" maxlength="500" /></label></details>

            <label v-if="configured" class="check consent"><input v-model="externalConsent" type="checkbox" />同意向 {{ health?.model_host }}（{{ health?.model_name }}）发送本次研究问题与必要的论文片段，并向所选文献来源发送检索词。<template v-if="health?.embedding_configured">配置的向量服务也会处理检索词和论文片段。</template><template v-if="health?.reranker">重排序服务 {{health.reranker.host}}（{{health.reranker.model}}）也会接收查询与最多30条候选证据。</template></label>
            <div class="form-foot"><button type="submit" class="primary" :disabled="!canStart">{{ busy ? '正在提交…' : '开始研究' }}</button><button v-if="configured === false" type="button" class="outline" @click="emit('navigate', 'api')">配置模型 API</button></div>
            <p v-if="startBlockers.length" class="muted" role="status">开始前还需：{{startBlockers.join('；')}}。</p>
          </form>
        </section>
        <section class="panel library-panel">
          <div class="panel-heading"><div><h2>论文库</h2><p class="muted">已选 {{ selected.length }} 篇</p></div><button class="outline" :disabled="uploading" @click="upload?.click()">{{ uploading ? '导入中…' : '导入 PDF' }}</button></div>
          <input ref="upload" type="file" accept=".pdf,application/pdf" multiple hidden @change="importPapers" />
          <div class="fields"><label>搜索论文<input v-model="librarySearch" placeholder="按标题搜索" /></label><label>全文状态<select v-model="libraryFilter"><option value="all">全部</option><option value="indexed">已解析</option><option value="available">已获取待解析</option><option value="unavailable">仅元数据</option><option value="failed">失败</option></select></label></div>
          <div v-if="!papers.length" class="empty">导入已有的 PDF，或通过文献来源检索。</div>
          <div v-else class="library-list">
            <div v-for="paper in filteredPapers" :key="paper.id"><label class="paper-item" :class="{ focused: props.paperId === paper.id }">
              <input v-model="selected" :value="paper.id" type="checkbox" :disabled="!['available', 'indexed', 'needs_ocr', 'failed'].includes(paper.full_text) || (selected.length >= 12 && !selected.includes(paper.id))" />
              <span><strong>{{ paper.title }}</strong><small>{{ [paper.year, fullText[paper.full_text], paper.full_text_note].filter(Boolean).join(' · ') }}</small><a v-if="paper.full_text !== 'unavailable'" :href="`/api/papers/${paper.id}/source`" target="_blank" rel="noopener noreferrer" @click.stop>打开原始全文</a></span>
            </label><button class="outline" @click="inspectingPaper=inspectingPaper===paper.id?'':paper.id">{{inspectingPaper===paper.id?'关闭详情':'查看详情、已有解析与证据'}}</button><PaperInspector v-if="inspectingPaper===paper.id" :paper-id="paper.id" /><button v-if="paper.full_text === 'indexed' && (paper.full_text_format ?? 'pdf') === 'pdf'" class="outline" :disabled="!!assetBusy" @click="enrichPaper(paper)">{{ assetBusy === paper.id ? '正在提取与分析图表…' : '重新提取与分析图表（可能调用Vision）' }}</button>
              <details v-if="assetResults[paper.id]"><summary>{{ assetResults[paper.id]!.figures.length }} 张图片 · {{ assetResults[paper.id]!.tables.length }} 处表格</summary><p v-for="warning in assetResults[paper.id]!.warnings" :key="warning">{{ warning }}</p><div v-for="figure in assetResults[paper.id]!.figures" :key="figure.image_id"><a :href="figure.image_url" target="_blank" rel="noopener noreferrer">第 {{ figure.page }} 页 · {{ figure.label || '未匹配图号' }}</a><span> · {{ figure.status === 'analyzed' ? '模型解读已保存（未人工核实）' : figure.error || figure.status }}</span></div><details v-for="table in assetResults[paper.id]!.tables" :key="table.table_id"><summary>第 {{ table.page }} 页 · {{ table.caption || '未匹配表号' }}</summary><div class="scroll-table"><table><tbody><tr v-for="(row,index) in table.rows" :key="index"><td v-if="table.row_labels?.length">{{ table.row_labels[index] }}</td><td v-for="(cell,column) in row" :key="column">{{ cell === null ? '[空/合并单元格]' : cell }}</td></tr></tbody></table></div></details></details>
            </div>
          </div>
        </section>
      </div>

      <section v-if="study && ['project', 'projects', 'tasks', 'reports'].includes(props.section)" class="panel workspace">
        <div class="panel-heading"><div><p class="eyebrow">当前研究</p><h2>{{ study.request.question }}</h2></div><div class="actions"><span class="status" :class="study.status">{{ statuses[study.status] ?? study.status }}</span><button v-if="active" class="outline" @click="cancel">取消</button><button v-else class="outline" @click="reuse">复用条件</button></div></div>
        <div v-if="study.status === 'waiting_review'" class="notice">
          <p>部分论文未通过审核。可使用已通过的论文生成报告，或先重试未通过的论文。</p>
          <div class="actions">
            <button :disabled="confirming || !result?.paper_analyses?.some((paper) => paper.approved)" @click="continueStage('confirm-partial')">使用通过的论文生成报告</button>
            <button class="outline" :disabled="confirming" @click="continueStage('retry-papers')">重试未通过的论文</button>
          </div>
        </div>
        <button v-if="study.status === 'review_failed' && result?.report && result?.paper_analyses?.some(entry => entry.approved)" class="outline" :disabled="confirming" @click="continueStage('retry-report')">重试综合报告审核（保留单篇）</button>
        <button v-if="['interrupted', 'error', 'cancelled'].includes(study.status)" class="outline" :disabled="confirming" @click="continueStage('resume')">恢复执行</button>
        <nav class="tabs" aria-label="研究成果"><button v-for="item in tabs" :key="item" :class="{ current: tab === item }" :aria-pressed="tab === item" @click="tab = item">{{ item }}</button></nav>
        <StudyActivity v-if="['tasks','project'].includes(props.section)" :study-id="study.id" />
        <div class="tab-content">
          <template v-if="tab === '过程'">
            <div v-if="result?.error" class="notice">{{ result.error }}</div>
            <div v-if="result?.plan" class="result-block"><h3>研究计划</h3><ul><li v-for="item in result.plan.questions" :key="item">{{ item }}</li></ul><p>研究范围 · {{result.plan.scope||'以研究问题为准'}}</p><p>检索词 · {{result.plan.queries.join('、')}}</p><p>纳入标准 · {{result.plan.inclusion.join('、')}}</p><p>排除标准 · {{result.plan.exclusion?.join('、')||'未单列，可在确认前编辑'}}</p><template v-if="study.status === 'waiting_plan'"><div v-if="planEditing"><label>子问题（每行一条）<textarea v-model="planQuestions" rows="3" /></label><label>检索词（每行一条）<textarea v-model="planQueries" rows="3" /></label><label>纳入标准（每行一条）<textarea v-model="planInclusion" rows="3" /></label><label>排除标准（每行一条）<textarea v-model="planExclusion" rows="2" /></label><label>输出/研究范围<textarea v-model="planScope" rows="2" /></label><button :disabled="confirming" @click="savePlan">保存计划修改</button><button class="outline" @click="planEditing=false">取消编辑</button></div><div v-else class="actions"><button :disabled="confirming" @click="continueStage('confirm-plan')">确认研究计划并继续</button><button class="outline" @click="editPlan">修改研究计划</button><button class="outline" :disabled="confirming" @click="continueStage('replan')">重新规划（调用模型，最多2次）</button></div></template></div>
            <div v-if="result?.coverage?.length" class="result-block"><h3>检索覆盖</h3><div v-for="(row, index) in result.coverage" :key="index" class="result-line"><span>{{ sourceNames[row.source] ?? row.source }} · {{ row.query }}</span><span>{{ row.error ?? (row.relevant_count === undefined ? `返回 ${row.count} 条` : `返回 ${row.count} 条，纳入 ${row.relevant_count} 条`) }}</span></div></div>
            <div v-if="result?.papers?.length" class="result-block">
              <h3>{{ study.status === 'waiting_papers' ? '确认纳入论文' : study.status === 'waiting_parse' ? '全文获取结果与解析选择' : '文献清单' }}</h3>
              <p v-if="study.status === 'waiting_papers'" class="muted">所有检索结果均保留。你可以调整初筛推荐，勾选最终纳入的论文。</p>
              <div v-for="paper in result.papers" :key="paper.id" class="paper-review">
                <div class="result-line">
                  <label><input v-if="study.status === 'waiting_papers' || study.status === 'waiting_parse' && result.included_paper_ids?.includes(paper.id)"
                    v-model="stageSelection" type="checkbox" :value="paper.id"
                    :disabled="confirming || study.status === 'waiting_parse' && !['available', 'indexed', 'needs_ocr', 'failed'].includes(paper.full_text)" /> {{ paper.title }}</label>
                  <span class="paper-state">{{ fullText[paper.full_text] ?? paper.full_text }}</span>
                </div>
                <p class="muted">{{ paper.authors?.join('、') || '作者未提供' }} · {{ paper.year ?? '年份未提供' }} · {{ paper.full_text_format?.toUpperCase() ?? 'PDF' }}<template v-if="paper.doi"> · DOI {{ paper.doi }}</template></p><details v-if="paper.abstract"><summary>摘要</summary><p>{{ paper.abstract }}</p></details>
                <p v-if="result.screening?.[paper.id]" class="muted">{{ result.screening[paper.id]?.reason }}</p>
                <p v-if="paper.full_text_note" class="muted">{{ paper.full_text_note }}</p>
                <label v-if="study.status==='waiting_papers'&&!stageSelection.includes(paper.id)">我的排除原因（可选）<input v-model="excludedReasons[paper.id]" maxlength="500" /></label><button class="outline" @click="inspectingPaper=inspectingPaper===paper.id?'':paper.id">查看全文验证与已有解析</button><PaperInspector v-if="inspectingPaper===paper.id" :paper-id="paper.id" />
                <a v-for="source in paper.sources.filter((source) => source.url)" :key="`${source.provider}:${source.url}`" :href="source.url" target="_blank" rel="noopener noreferrer">{{ sourceNames[source.provider] ?? source.provider }} </a>
              </div>
              <div v-if="study.status === 'waiting_papers'" class="actions">
                <button :disabled="confirming || !stageSelection.length" @click="continueStage('confirm-papers')">确认纳入并获取全文（{{ stageSelection.length }}）</button>
              </div>
              <div v-if="study.status === 'waiting_parse'" class="actions">
                <button :disabled="confirming || !stageSelection.length" @click="continueStage('confirm-parse')">解析选定全文并分析（{{ stageSelection.length }}）</button>
                <button class="outline" :disabled="confirming||browserConnecting" @click="continueStage('retry-fulltext')">换渠道重试全文</button>
                <button v-if="studyBrowserSources.length" class="outline" :disabled="confirming||browserConnecting" @click="continueStage('retry-fulltext','browser')">改用浏览器获取全文</button>
              </div>
              <div v-if="study.status==='waiting_parse'&&studyBrowserSources.length" class="source-initialization"><strong>本研究的浏览器备用渠道</strong><p>Paper MCP 找不到全文时，会在本次所选网站按 DOI 或完整标题核对。浏览器断开或登录失效时先重新授权；“改用浏览器”会跳过 Paper MCP。</p><a v-for="provider in studyBrowserSources" :key="provider" :href="provider==='cnki'?'https://www.cnki.net/':'https://www.sciencedirect.com/'" target="_blank" rel="noopener noreferrer">打开{{sourceNames[provider]}}登录页 ↗ </a><button class="outline" :disabled="browserConnecting||confirming" @click="connectStudyBrowser">{{browserConnecting?'等待Chrome授权…':'授权浏览器并检测登录'}}</button><p v-for="provider in studyBrowserSources" :key="provider">{{sourceNames[provider]}}：{{sourceStates[provider]?.message??'尚未检测'}}</p><p v-if="accessNotice" role="status">{{accessNotice}}</p></div>
            </div>
            <h3>执行日志</h3><ol class="timeline"><li v-for="event in events" :key="event.id"><time>{{ new Date(event.created).toLocaleTimeString('zh-CN') }}</time><span>{{ logMessage(event) }}</span></li></ol><p v-if="!events.length" class="muted">正在加载执行日志。</p>
          </template>
          <template v-else-if="tab === '单篇'">
            <p v-if="!result?.paper_analyses?.length" class="empty">暂无单篇分析。</p>
            <article v-for="entry in result?.paper_analyses ?? []" :key="entry.paper_id" class="result-block">
              <div class="result-line"><h3>{{ entry.title }}</h3><span class="status" :class="entry.approved ? 'approved' : 'review_failed'">{{ entry.approved ? '审核通过' : '审核未通过' }}</span></div>
              <details v-if="entry.report"><summary>单篇研究报告 · {{ entry.report.title }}</summary><div class="actions"><button class="outline" @click="downloadSingleReport(entry)">导出单篇 Markdown</button></div><p>{{ entry.report.scope }}</p><p v-for="(claim, index) in entry.report.conclusions" :key="index">{{ claim.text }} <button v-for="id in claim.evidence" :key="id" class="citation" @click="openEvidence(id)">原文</button></p><h4 v-if="entry.report.limitations.length">报告局限</h4><ul><li v-for="item in entry.report.limitations" :key="item">{{ item }}</li></ul></details><p>{{ entry.analysis.background }}</p><p>{{ entry.analysis.methods }}</p>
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
            <section v-if="editingReport" class="report-edit"><div class="result-line"><h3>人工修订草稿 · 待重新核查</h3><span>{{ selectedVersion ? '已保存的修订版本' : '正在编辑' }}</span></div><textarea v-model="reportText" rows="22" aria-label="报告编辑正文"></textarea><div class="actions"><button class="primary" :disabled="draftSaving" @click="saveDraft">{{draftSaving?'保存中…':'保存新版本'}}</button><button class="outline" @click="exportDraft">导出草稿</button><button class="outline" @click="editingReport = false">返回原始 AI 报告</button></div><div v-for="version in draftVersions" :key="version.id" class="result-line"><span>{{ new Date(version.created).toLocaleString() }} · 人工草稿</span><button class="outline" @click="beginReportEdit(version)">载入此版本</button></div></section>
            <p v-if="!result?.report" class="empty">暂无综合报告。</p>
            <article v-else-if="!editingReport"><div class="result-line"><h3>{{ result.report.title }}</h3><div class="actions"><button class="outline" @click="beginReportEdit()">编辑与版本</button><button class="outline" @click="downloadReport">导出简版 Markdown</button><a class="outline" :href="`/api/studies/${study.id}/export`">导出完整研究 Markdown</a></div></div><p>{{ result.report.scope }}</p><ul><li v-for="(claim, index) in result.report.conclusions" :key="index">{{ claim.text }} <button v-for="id in claim.evidence" :key="id" class="citation" @click="openEvidence(id)">原文</button></li></ul><h3>研究局限</h3><ul><li v-for="item in result.report.limitations" :key="item">{{ item }}</li></ul></article>
          </template>
          <template v-else>
            <p v-if="!result?.audit_log?.length" class="empty">暂无审核记录。</p>
            <article v-for="(audit, index) in result?.audit_log ?? []" :key="index" class="result-block"><div class="result-line"><h3>{{ audit.phase === 'paper' ? (result?.papers?.find((paper) => paper.id === audit.paper_id)?.title ?? '单篇分析') : '综合报告' }} · {{ audit.cycle ? `重试批次 ${audit.cycle} · ` : '' }}第 {{ audit.attempt }} 次审核</h3><span class="status" :class="audit.approved ? 'approved' : 'review_failed'">{{ audit.approved ? '通过' : '退回' }}</span></div><ul v-if="audit.issues.length"><li v-for="(issue, issueIndex) in audit.issues" :key="issueIndex"><strong>{{issue.target||'未指定字段'}}：</strong>{{ issue.reason }} <button v-for="id in issue.evidence" :key="id" class="citation" @click="openEvidence(id)">原文</button></li></ul></article>
          </template>
        </div>
      </section>
      <section v-else-if="props.section === 'project'" class="empty-workspace"><h2>研究成果</h2><p>提交研究后，在此查看执行过程、论文分析、比较矩阵和审核记录。</p></section>
    </div>

    <div v-if="evidence" class="backdrop" @click.self="evidence = null" @keydown.esc="evidence = null">
      <section class="evidence-panel" role="dialog" aria-modal="true" aria-label="论文原文证据">
        <div class="panel-heading"><div><p class="eyebrow">原文证据</p><h2>{{ evidence.page ? `第 ${evidence.page} 页` : evidence.locator || '结构化正文' }} · {{ evidence.section }}</h2></div><button class="outline" autofocus @click="evidence = null">关闭</button></div>
        <p v-if="evidence.origin === 'model_interpretation'" role="note">模型图表解读 · 未经人工核实，估读不能当作原始实验数据。</p>
        <img v-if="evidence.metadata?.image_url" :src="evidence.metadata.image_url" alt="论文原始图表区域" style="max-width:100%;max-height:420px;object-fit:contain" />
        <p class="break-id">Evidence ID：{{evidence.id}} · Paper ID：{{evidence.paper_id}}</p><pre>{{ evidence.text }}</pre><a :href="`/api/papers/${encodeURIComponent(evidence.paper_id)}/${evidence.page ? 'pdf#page=' + evidence.page : 'source#' + encodeURIComponent(evidence.id)}`" target="_blank" rel="noopener noreferrer">打开原文位置 ↗</a>
      </section>
    </div>
  </div>
</template>
