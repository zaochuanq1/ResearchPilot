<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import AppIcon from './AppIcon.vue'
import SystemReadiness from './SystemReadiness.vue'

type Project = {
  id: string; status: string; created: string; updated_at?: string; paper_count?: number;
  report_available?: boolean; report_title?: string; request: { question: string; paper_ids: string[] }
}
type Paper = { id: string; title: string; year?: number; full_text: string; authors?: string[] }
const emit = defineEmits<{ navigate: [page: string, id?: string] }>()
const projects = ref<Project[]>([])
const papers = ref<Paper[]>([])
const loading = ref(true)
const error = ref('')
const search = ref('')
const filter = ref('recent')
const refreshedAt = ref('')
let timer: number | undefined
let disposed = false
let requestActive = false
const statusNames: Record<string, string> = {
  queued: '排队中', running: '执行中', waiting_plan: '待确认计划', waiting_papers: '待确认纳入',
  waiting_parse: '待选择解析', waiting_review: '待确认报告范围', approved: '审核通过', review_failed: '审核未通过',
  needs_full_text: '需要全文', no_relevant_papers: '未找到相关文献', sources_unavailable: '来源不可用',
  error: '执行异常', cancelled: '已取消', interrupted: '已中断',
}
const ordered = computed(() => projects.value.slice().sort((a, b) => Date.parse(b.updated_at ?? b.created) - Date.parse(a.updated_at ?? a.created)))
const waiting = computed(() => ordered.value.filter((project) => project.status.startsWith('waiting_')))
const running = computed(() => ordered.value.filter((project) => ['queued', 'running'].includes(project.status)))
const recent = computed(() => (filter.value === 'waiting' ? waiting.value : ordered.value)
  .filter((project) => project.request.question.toLowerCase().includes(search.value.trim().toLowerCase())).slice(0, 6))
const reports = computed(() => ordered.value.filter((project) => project.report_available).slice(0, 3))
const fullText: Record<string, string> = { available: '全文已保存', indexed: '已解析', unavailable: '仅元数据', needs_ocr: '需要 OCR', failed: '解析失败' }

function tone(status: string) {
  if (status.startsWith('waiting_') || ['needs_full_text', 'interrupted'].includes(status)) return 'warning'
  if (['error', 'review_failed', 'sources_unavailable'].includes(status)) return 'danger'
  if (status === 'approved') return 'success'
  return ['queued', 'running'].includes(status) ? 'info' : 'neutral'
}

function date(value: string) {
  return new Date(value).toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false })
}

async function refresh() {
  if (requestActive) return
  requestActive = true
  try {
    const responses = await Promise.all([fetch('/api/studies'), fetch('/api/papers')])
    if (responses.some((response) => !response.ok)) throw new Error('暂时无法读取工作区，请重试。')
    const [records, library] = await Promise.all(responses.map((response) => response.json()))
    if (disposed) return
    projects.value = records
    papers.value = library
    error.value = ''
    refreshedAt.value = new Date().toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' })
  } catch (value) {
    if (!disposed) error.value = value instanceof Error ? value.message : '工作区连接失败。'
  } finally {
    requestActive = false
    if (!disposed) loading.value = false
  }
}

onMounted(() => { void refresh(); timer = window.setInterval(() => { void refresh() }, 15000) })
onUnmounted(() => { disposed = true; window.clearInterval(timer) })
</script>

<template>
  <div class="dashboard">
    <header class="page-heading">
      <div><h1>科研工作台</h1><p class="page-description">从研究主题到原文证据，接续你的文献研究。</p></div>
      <button class="primary" @click="emit('navigate', 'new')"><AppIcon name="plus" :size="16" />新建研究</button>
    </header>
    <SystemReadiness />
    <div v-if="error" class="notice" role="alert"><span>{{ error }}</span><button class="text-button" @click="refresh">重试</button></div>
    <div v-if="loading" class="dashboard-loading" role="status"><div class="skeleton" v-for="n in 4" :key="n"></div><p>正在读取研究项目…</p></div>
    <template v-else>
      <div class="dashboard-main">
        <section class="workspace-surface recent-projects" aria-label="最近研究项目">
          <div class="section-toolbar"><h2>最近研究项目</h2><button class="text-button" @click="emit('navigate', 'projects')">查看全部<AppIcon name="arrow" :size="14" /></button></div>
          <div class="project-controls"><div class="segment"><button :class="{ selected: filter === 'recent' }" @click="filter = 'recent'">最近项目</button><button :class="{ selected: filter === 'waiting' }" @click="filter = 'waiting'">待确认<span v-if="waiting.length">{{ waiting.length }}</span></button></div><label class="search-field"><AppIcon name="search" :size="15" /><input v-model="search" aria-label="搜索最近研究项目" placeholder="搜索研究项目" /></label></div>
          <div v-if="recent.length" class="table-scroll"><table class="project-table"><thead><tr><th>研究主题</th><th>论文</th><th>状态</th><th>创建时间</th><th>最近更新</th></tr></thead><tbody><tr v-for="project in recent" :key="project.id"><td><button class="project-link" :title="project.request.question" @click="emit('navigate', 'project', project.id)"><span class="project-glyph"><AppIcon name="projects" :size="16" /></span><span>{{ project.request.question }}</span></button></td><td class="number">{{ project.paper_count ?? '—' }}</td><td><span class="status-pill" :data-tone="tone(project.status)"><i></i>{{ statusNames[project.status] ?? project.status }}</span></td><td class="date-cell">{{ date(project.created) }}</td><td class="date-cell">{{ date(project.updated_at ?? project.created) }}</td></tr></tbody></table></div>
          <div v-else class="empty-state"><AppIcon name="projects" :size="30" /><h3>{{ search ? '没有匹配的研究项目' : filter === 'waiting' ? '当前没有待确认项目' : '开始你的第一个研究项目' }}</h3><p>{{ search ? '试试其他研究主题关键词。' : '创建研究后，计划、文献和成果会保存在这里。' }}</p><button v-if="!search && filter === 'recent'" class="outline" @click="emit('navigate', 'new')">新建研究</button></div>
          <footer class="surface-footer"><span>按最近活动排序</span><span>更新于 {{ refreshedAt }}</span></footer>
        </section>
        <aside class="dashboard-side">
          <section class="workspace-surface" aria-label="执行中的 Agent 任务"><div class="section-toolbar"><h2>Agent 任务</h2><AppIcon name="tasks" :size="16" /></div><div v-if="running.length" class="activity-list"><button v-for="project in running.slice(0, 3)" :key="project.id" class="activity-row" @click="emit('navigate', 'tasks', project.id)"><span class="activity-indicator running"></span><span><strong>{{ project.request.question }}</strong><small>Supervisor · {{ statusNames[project.status] }}</small></span><AppIcon name="arrow" :size="14" /></button></div><div v-else class="quiet-empty"><span class="quiet-symbol"><AppIcon name="check" :size="18" /></span><div><strong>当前没有执行中的任务</strong><p>提交研究后可在任务中心查看进展。</p></div></div><button class="section-link" @click="emit('navigate', 'tasks')">打开任务中心<AppIcon name="arrow" :size="14" /></button></section>
          <section class="workspace-surface" aria-label="等待用户确认"><div class="section-toolbar"><h2>等待你确认</h2><span v-if="waiting.length" class="count-label">{{ waiting.length }}</span></div><div v-if="waiting.length" class="activity-list"><button v-for="project in waiting.slice(0, 3)" :key="project.id" class="activity-row" @click="emit('navigate', 'project', project.id)"><span class="activity-indicator warning"></span><span><strong>{{ project.request.question }}</strong><small>{{ statusNames[project.status] }}</small></span><AppIcon name="arrow" :size="14" /></button></div><div v-else class="quiet-empty"><span class="quiet-symbol"><AppIcon name="clock" :size="18" /></span><div><strong>暂无待确认事项</strong><p>论文纳入和全文解析选择会在这里提醒。</p></div></div></section>
        </aside>
      </div>
      <div class="dashboard-bottom">
        <section class="workspace-surface" aria-label="最近文献"><div class="section-toolbar"><h2>最近文献</h2><button class="text-button" @click="emit('navigate', 'library')">文献库<AppIcon name="arrow" :size="14" /></button></div><div v-if="papers.length" class="resource-list"><button v-for="paper in papers.slice(0, 4)" :key="paper.id" class="resource-row" @click="emit('navigate', 'library', paper.id)"><span class="resource-icon"><AppIcon name="file" :size="18" /></span><span class="resource-copy"><strong>{{ paper.title }}</strong><small>{{ paper.authors?.slice(0, 2).join('、') || '作者信息未提供' }}<template v-if="paper.year"> · {{ paper.year }}</template></small></span><span class="resource-state">{{ fullText[paper.full_text] ?? paper.full_text }}</span></button></div><div v-else class="quiet-empty"><AppIcon name="library" :size="24" /><div><strong>文献库还是空的</strong><p>导入已有 PDF，或在新研究中检索论文。</p></div></div></section>
        <section class="workspace-surface" aria-label="最近报告"><div class="section-toolbar"><h2>最近报告</h2><button class="text-button" @click="emit('navigate', 'reports')">报告中心<AppIcon name="arrow" :size="14" /></button></div><div v-if="reports.length" class="resource-list"><button v-for="project in reports" :key="project.id" class="resource-row" @click="emit('navigate', 'reports', project.id)"><span class="resource-icon report"><AppIcon name="reports" :size="18" /></span><span class="resource-copy"><strong>{{ project.report_title || project.request.question }}</strong><small>{{ date(project.updated_at ?? project.created) }}</small></span><span class="status-pill" :data-tone="project.status === 'approved' ? 'success' : 'warning'">{{ project.status === 'approved' ? '正式报告' : '草稿' }}</span></button></div><div v-else class="quiet-empty"><AppIcon name="reports" :size="24" /><div><strong>尚未生成研究报告</strong><p>完成分析后，在这里继续阅读和核查引用。</p></div></div></section>
      </div>
    </template>
  </div>
</template>
