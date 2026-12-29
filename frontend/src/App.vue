<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import AppIcon from './AppIcon.vue'
import DashboardPage from './DashboardPage.vue'
import ResearchWorkspace from './ResearchWorkspace.vue'

const navigation = [
  { id: 'dashboard', title: '工作台', icon: 'home', group: '工作区' },
  { id: 'projects', title: '我的项目', icon: 'projects', group: '工作区' },
  { id: 'library', title: '文献库', icon: 'library', group: '工作区' },
  { id: 'tasks', title: '任务中心', icon: 'tasks', group: '工作区' },
  { id: 'reports', title: '报告中心', icon: 'reports', group: '工作区' },
  { id: 'api', title: 'API 管理', icon: 'api', group: '系统' },
  { id: 'tools', title: '工具管理', icon: 'settings', group: '系统' },
  { id: 'sources', title: '文献来源', icon: 'sources', group: '系统' },
  { id: 'mcp', title: 'MCP 管理', icon: 'mcp', group: '系统' },
  { id: 'services', title: '服务管理', icon: 'settings', group: '系统' },
  { id: 'settings', title: '系统设置', icon: 'settings', group: '系统' },
]
const page = ref('dashboard')
const studyId = ref<string>()
const paperId = ref<string>()
const collapsed = ref(false)
const activeNav = computed(() => ['project', 'new'].includes(page.value) ? 'projects' : page.value)
const title = computed(() => page.value === 'new' ? '新建研究' : page.value === 'project' ? '研究项目' : navigation.find((entry) => entry.id === page.value)?.title ?? '工作台')
const group = computed(() => navigation.find((entry) => entry.id === activeNav.value)?.group ?? '工作区')

function syncRoute() {
  const [route, id] = window.location.hash.replace(/^#\/?/, '').split('/')
  const valid = [...navigation.map((entry) => entry.id), 'new', 'project']
  page.value = route && valid.includes(route) ? route : 'dashboard'
  paperId.value=page.value==='library'?id:undefined
  studyId.value=['project','reports','tasks'].includes(page.value)?id:undefined
}

function navigate(destination: string, id?: string) {
  window.location.hash = '/' + destination + (id ? '/' + encodeURIComponent(id) : '')
  syncRoute()
}

function toggleSidebar() {
  collapsed.value = !collapsed.value
  try { localStorage.setItem('researchpilot.sidebar.collapsed', String(collapsed.value)) } catch { /* Optional browser preference. */ }
}

onMounted(() => {
  try { collapsed.value = localStorage.getItem('researchpilot.sidebar.collapsed') === 'true' } catch { /* Use the default layout. */ }
  syncRoute()
  window.addEventListener('hashchange', syncRoute)
})
onUnmounted(() => window.removeEventListener('hashchange', syncRoute))
</script>

<template>
  <div class="app-shell" :class="{ 'nav-collapsed': collapsed }">
    <aside class="app-sidebar" aria-label="主导航">
      <a class="app-brand" href="#/dashboard" aria-label="ResearchPilot 工作台"><span class="brand-symbol"><svg viewBox="0 0 28 28" fill="none" aria-hidden="true"><path d="M7 21V7h7a5 5 0 0 1 0 10H7m7 0 7 5" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" /></svg></span><span class="brand-name">ResearchPilot<small>科研文献工作区</small></span></a>
      <nav aria-label="主导航">
        <section v-for="section in ['工作区', '系统']" :key="section" class="nav-group"><h2>{{ section }}</h2><a v-for="item in navigation.filter((entry) => entry.group === section)" :key="item.id" :href="`#/${item.id}`" :aria-label="item.title" class="nav-link" :class="{ current: activeNav === item.id }" :aria-current="activeNav === item.id ? 'page' : undefined" :title="collapsed ? item.title : undefined"><AppIcon :name="item.icon" :size="18" /><span>{{ item.title }}</span></a></section>
      </nav>
      <div class="nav-footer"><span class="local-workspace"><i></i><span>本地工作区</span></span><button class="collapse-button" :aria-label="collapsed ? '展开导航' : '折叠导航'" :aria-expanded="!collapsed" @click="toggleSidebar"><AppIcon name="collapse" :size="18" /></button></div>
    </aside>
    <div class="app-body">
      <header class="app-topbar"><div class="breadcrumb"><span>{{ group }}</span><span class="crumb-separator">/</span><strong>{{ title }}</strong></div></header>
      <main class="app-content" :class="{ 'is-dashboard': page === 'dashboard' }">
        <DashboardPage v-if="page === 'dashboard'" @navigate="navigate" />
        <header v-else class="page-heading legacy-page-heading"><div><h1>{{ title }}</h1><p v-if="page === 'new'" class="page-description">提出研究问题，选择已有论文或外部检索来源。</p></div><button v-if="page === 'projects'" class="primary" @click="navigate('new')"><AppIcon name="plus" :size="16" />新建研究</button></header>
        <ResearchWorkspace v-show="page !== 'dashboard'" :section="page" :study-id="studyId" :paper-id="paperId" @navigate="navigate" />
      </main>
    </div>
  </div>
</template>
