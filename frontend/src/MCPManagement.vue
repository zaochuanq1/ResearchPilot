<script setup lang="ts">
import { onMounted, ref } from 'vue'

type Config = {
  name: string; transport: string; command: string; args: string[]; cwd: string; url: string;
  enabled: boolean; auth_header: string; keep_alive?: boolean; purpose?: string; timeout_seconds?: number; paper_sources?: string; browser_mode?: string; chrome_download_dir?: string
}
type Server = {
  id: string; config: Config; status: string; last_error: string; auth_required: boolean;
  tools: { name: string; description: string; input_schema: Record<string, unknown>; enabled: boolean }[];
  calls: { at: string; action: string; ok: boolean }[]
}
const emit = defineEmits<{ changed: [] }>()
const servers = ref<Server[]>([])
const editing = ref('')
const browserMode = ref('extension')
const chromeDownloadDir = ref('')
type BrowserStatus = { mode: string; state: string; providers: string[]; message: string; checked_at?: string }
const browserStatus = ref<Record<string, BrowserStatus>>({})
function isExtension(server: Server) { return server.config.args.includes('--extension') }
const name = ref('Paper Search MCP')
const purpose = ref('generic')
const paperSources = ref('europepmc,openalex')
const transport = ref('stdio')
const keepAlive = ref(false)
const timeoutSeconds = ref(90)
const command = ref('')
const args = ref('[]')
const cwd = ref('')
const url = ref('')
const token = ref('')
const authHeader = ref('Authorization')
const busy = ref(false)
const error = ref('')
const notice = ref('')

async function request<T>(path = '', method = 'GET', body?: unknown): Promise<T> {
  const response = await fetch('/api/mcp/servers' + path, {
    method, headers: { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  })
  const data = await response.json()
  if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'MCP 操作失败。')
  return data as T
}

async function refresh() {
  servers.value = await request<Server[]>()
  await Promise.all(servers.value.filter(isExtension).map(async server => {
    browserStatus.value[server.id] = await request<BrowserStatus>('/' + server.id + '/browser-status').catch(() => ({mode: 'extension', state: 'disconnected', providers: [], message: '状态暂不可用'}))
  }))
  emit('changed')
}

async function operate(action: () => Promise<void>) {
  busy.value = true
  error.value = notice.value = ''
  try { await action() } catch (value) {
    error.value = value instanceof Error ? value.message : 'MCP 操作失败。'
    await refresh().catch(() => {})
  } finally { busy.value = false }
}

function edit(server?: Server) {
  editing.value = server?.id ?? ''
  name.value = server?.config.name ?? 'Paper Search MCP'
  purpose.value = server?.config.purpose ?? 'generic'
  browserMode.value = server ? (isExtension(server) ? 'extension' : 'standalone') : 'extension'
  chromeDownloadDir.value = server?.config.chrome_download_dir ?? ''
  paperSources.value = server?.config.paper_sources ?? 'europepmc,openalex'
  transport.value = server?.config.transport ?? 'stdio'
  keepAlive.value = server?.config.keep_alive ?? false
  timeoutSeconds.value = server?.config.timeout_seconds ?? 90
  command.value = server?.config.command ?? ''
  args.value = JSON.stringify(server?.config.args ?? [], null, 2)
  cwd.value = server?.config.cwd ?? ''
  url.value = server?.config.url ?? ''
  authHeader.value = server?.config.auth_header ?? 'Authorization'
  token.value = ''
}

async function save() {
  await operate(async () => {
    let argumentsList: unknown = []
    try { argumentsList = JSON.parse(args.value) } catch { throw new Error('启动参数请填写 JSON 字符串数组。') }
    if (!Array.isArray(argumentsList) || argumentsList.some((item) => typeof item !== 'string')) {
      throw new Error('启动参数请填写 JSON 字符串数组。')
    }
    await request(editing.value ? '/' + editing.value : '', editing.value ? 'PUT' : 'POST', {
      name: name.value, purpose: purpose.value, browser_mode: purpose.value === 'browser' ? browserMode.value : null, chrome_download_dir: chromeDownloadDir.value, paper_sources: paperSources.value, transport: transport.value, command: command.value, args: argumentsList,
      cwd: cwd.value, url: url.value, token: token.value, auth_header: authHeader.value,
      keep_alive: keepAlive.value, timeout_seconds: timeoutSeconds.value,
      enabled: servers.value.find((server) => server.id === editing.value)?.config.enabled ?? true,
    })
    token.value = ''
    notice.value = '配置已保存，可测试连接并发现工具。'
    await refresh()
    edit()
  })
}

async function discover(server: Server) {
  await operate(async () => {
    const updated = await request<Server>('/' + server.id + '/discover', 'POST')
    await refresh()
    notice.value = `连接测试通过，发现 ${updated.tools.length} 个工具。可按需启用。`
  })
}

async function createExtension(server: Server) {
  await operate(async () => {
    await request('/' + server.id + '/browser-use-extension', 'POST')
    await refresh()
    notice.value = 'Chrome 扩展配置已添加，原独立 Chromium 未修改。请安装官方扩展并手动登录，然后连接授权。'
  })
}
async function connectBrowser(server: Server) {
  await operate(async () => {
    notice.value = '请在 Chrome 官方授权页选择知网与 ScienceDirect 标签页，手动确认。'
    browserStatus.value[server.id] = await request<BrowserStatus>('/' + server.id + '/browser-connect', 'POST')
    notice.value = browserStatus.value[server.id].message
    await refresh()
  })
}
async function disconnectBrowser(server: Server) {
  await operate(async () => {
    browserStatus.value[server.id] = await request<BrowserStatus>('/' + server.id + '/browser-disconnect', 'POST')
    notice.value = '已断开 ResearchPilot，不关闭 Chrome 标签页。'
    await refresh()
  })
}

async function login(server: Server, provider: string) {
  await operate(async () => {
    await request('/' + server.id + '/browser-login', 'POST', { provider })
    notice.value = '独立浏览器已打开，请在浏览器窗口中手动完成个人或机构登录。窗口会保持打开。'
    await refresh()
  })
}

async function toggle(server: Server, tool?: Server['tools'][number]) {
  await operate(async () => {
    await request('/' + server.id + (tool ? '/tools' : ''), 'PATCH', tool
      ? { name: tool.name, enabled: !tool.enabled } : { enabled: !server.config.enabled })
    await refresh()
  })
}

onMounted(() => refresh().catch((value) => { error.value = String(value) }))
</script>

<template>
  <section class="mcp-management" aria-label="MCP 管理">
    <h2>MCP 管理</h2>
    <p class="muted">为 Paper Search MCP、Browser MCP 分别添加服务。连接配置保存在本机，访问令牌暂存于当前进程。</p>
    <div v-if="error" class="notice" role="alert">{{ error }}</div>
    <p v-if="notice" role="status">{{ notice }}</p>
    <form class="mcp-form" @submit.prevent="save">
      <label>服务名称<input v-model="name" required /></label>
      <label>用途<select v-model="purpose"><option value="generic">通用工具</option><option value="paper">论文检索与下载</option><option value="browser">浏览器</option></select></label>
      <label v-if="purpose === 'browser'">浏览器模式<select v-model="browserMode"><option value="extension">Chrome 官方扩展（推荐）</option><option value="standalone">独立 Chromium（手动启用）</option></select></label>
      <label v-if="purpose === 'browser' && browserMode === 'extension'" class="mcp-wide">Chrome 下载目录（留空使用用户 Downloads）<input v-model="chromeDownloadDir" placeholder="可填写 Chrome 设置中的自定义下载路径" /></label>
      <label v-if="purpose === 'paper'" class="mcp-wide">检索来源（逗号分隔）<input v-model="paperSources" placeholder="europepmc,openalex,arxiv" required /></label>
      <label>连接方式<select v-model="transport"><option value="stdio">本机程序（stdio）</option><option value="http">Streamable HTTP</option></select></label>
      <template v-if="transport === 'stdio'">
        <label>启动程序<input v-model="command" placeholder="已安装的 Python、uv 或服务启动程序路径" required /></label>
        <label>工作目录<input v-model="cwd" placeholder="服务解压后的完整目录" /></label>
        <label class="mcp-wide">启动参数（JSON 数组）<textarea v-model="args" rows="3" spellcheck="false" placeholder='["-m", "服务模块名"]'></textarea></label>
      </template>
      <template v-else>
        <label class="mcp-wide">服务地址<input v-model="url" type="url" required placeholder="http://127.0.0.1:端口/mcp" /></label>
        <label>鉴权方式<select v-model="authHeader"><option value="Authorization">Bearer Token</option><option value="X-MCP-Key">X-MCP-Key</option></select></label>
        <label>访问令牌（如需要）<input v-model="token" type="password" autocomplete="off" /></label>
      </template>
      <label>调用超时（秒）<input v-model.number="timeoutSeconds" type="number" min="10" max="600" required /></label>
      <label class="mcp-wide"><span><input v-model="keepAlive" type="checkbox" /> 保持连接（浏览器服务可保留窗口，供手动登录）</span></label>
      <div class="actions mcp-wide"><button class="primary" :disabled="busy">{{ editing ? '更新服务配置' : '添加 MCP 服务' }}</button><button v-if="editing" type="button" class="outline" @click="edit()">取消编辑</button></div>
    </form>
    <p v-if="!servers.length" class="muted">尚未添加 MCP 服务。取得安装目录后，可在此配置。</p>
    <article v-for="server in servers" :key="server.id" class="mcp-server">
      <div class="result-line"><h3>{{ server.config.name }}</h3><span>{{ !server.config.enabled ? '已停用' : server.status === 'connected' ? '最近测试通过' : server.status === 'error' ? '测试失败' : '待测试' }}</span></div>
      <p>{{ server.config.transport === 'stdio' ? server.config.command : server.config.url }}</p>
      <p v-if="server.last_error" class="notice">{{ server.last_error }}</p>
      <div class="actions">
        <button type="button" class="primary" :disabled="busy || !server.config.enabled" @click="discover(server)">测试连接并发现工具</button>
        <button type="button" class="outline" :disabled="busy" @click="toggle(server)">{{ server.config.enabled ? '停用' : '启用' }}</button>
        <button type="button" class="outline" :disabled="busy" @click="edit(server)">编辑配置</button>
      </div>
      <div v-if="server.config.purpose === 'browser' && isExtension(server)">
        <p>Chrome 扩展：{{ browserStatus[server.id]?.message ?? '等待连接' }}</p>
        <p>已授权来源：{{ browserStatus[server.id]?.providers.join('、') || '无' }}</p>
        <p><a href="https://chromewebstore.google.com/detail/playwright-extension/mmlmfjhmonkocbjadbfplnigmagldckm" target="_blank" rel="noopener noreferrer">安装官方 Playwright 扩展</a>；打开所需网站并手动登录，不导入 Cookie。</p>
        <div class="actions"><button type="button" class="primary" :disabled="busy || !server.config.enabled" @click="connectBrowser(server)">连接 / 检测授权</button><button type="button" class="outline" :disabled="busy" @click="disconnectBrowser(server)">断开浏览器</button></div>
      </div>
      <div v-else-if="server.config.purpose === 'browser'" class="actions">
        <button type="button" class="primary" :disabled="busy" @click="createExtension(server)">添加 Chrome 官方扩展连接</button>
        <button type="button" class="outline" :disabled="busy || !server.config.enabled" @click="login(server, 'sciencedirect')">打开 ScienceDirect 登录窗口</button>
        <button type="button" class="outline" :disabled="busy || !server.config.enabled" @click="login(server, 'cnki')">打开知网登录窗口</button>
      </div>
      <details v-if="server.tools.length"><summary>工具清单（{{ server.tools.length }}）</summary>
        <div v-for="tool in server.tools" :key="tool.name" class="mcp-tool">
          <label><input type="checkbox" :checked="tool.enabled" :disabled="busy" @change="toggle(server, tool)" /> {{ tool.name }}</label>
          <p>{{ tool.description }}</p>
          <details><summary>输入参数</summary><pre>{{ JSON.stringify(tool.input_schema, null, 2) }}</pre></details>
        </div>
      </details>
      <details v-if="server.calls.length"><summary>最近调用记录</summary><p v-for="(call, index) in server.calls.slice().reverse()" :key="index">{{ new Date(call.at).toLocaleString() }} · {{ call.action }} · {{ call.ok ? '成功' : '失败' }}</p></details>
    </article>
  </section>
</template>

<style scoped>
.mcp-management { margin-top: 24px; padding-top: 24px; border-top: 1px solid #e5e7eb; }
.mcp-form { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; }
.mcp-form input:not([type="checkbox"]), .mcp-form select { display: block; width: 100%; margin-top: 6px; border: 1px solid var(--line); background: var(--paper); border-radius: 7px; padding: 9px 10px; color: var(--ink); font: inherit; }
.mcp-server > p { margin: 8px 0; overflow-wrap: anywhere; }
.mcp-management > p { margin: 10px 0 16px; }
.mcp-wide { grid-column: 1 / -1; }
.mcp-server { margin-top: 20px; padding: 18px; border: 1px solid #e5e7eb; border-radius: 12px; }
.mcp-tool { padding: 12px 0; border-top: 1px solid #e5e7eb; }
summary { cursor: pointer; margin: 12px 0; }
pre { overflow: auto; max-height: 260px; font-size: 13px; }
@media (max-width: 700px) { .mcp-form { grid-template-columns: 1fr; } }
</style>
