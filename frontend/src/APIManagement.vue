<script setup lang="ts">
import { onMounted, ref } from 'vue'

type Connection = {
  id: string; provider: string; purpose: string; interface: string; base_url: string; model: string;
  key_mask: string; enabled: boolean; timeout_seconds: number; status: string;
  last_test: { at: string; ok: boolean; message: string } | null
}
type Call = { at: string; model: string; ok: boolean; http_status?: number; elapsed_ms: number; usage: Record<string, number> }
const connections = ref<Connection[]>([])
const editing = ref('')
const provider = ref('Alibaba Cloud Bailian')
const purpose = ref<'vision' | 'embedding' | 'reranker'>('vision')
const dimensions = ref(1024)
const baseUrl = ref('')
const model = ref('qwen3.7-plus')
const apiKey = ref('')
const timeoutSeconds = ref(150)
const enabled = ref(true)
const busy = ref(false)
const error = ref('')
const notice = ref('')
const calls = ref<Record<string, Call[]>>({})
const textCalls=ref<Call[]>([])
const textConfig=ref<{base_url:string;model:string;key_configured:boolean}|null>(null)
async function textUsage(){const [c,r]=await Promise.all([fetch('/api/connections/model'),fetch('/api/connections/model/calls')]);if(c.ok)textConfig.value=await c.json();if(r.ok)textCalls.value=await r.json()}

async function request<T>(path = '', method = 'GET', body?: unknown): Promise<T> {
  const response = await fetch('/api/connections/apis' + path, {
    method, headers: { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  })
  const data = await response.json()
  if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'API 配置操作失败。')
  return data as T
}

async function refresh() { connections.value = await request<Connection[]>() }

async function operate(action: () => Promise<void>) {
  busy.value = true
  error.value = notice.value = ''
  try { await action() } catch (value) {
    error.value = value instanceof Error ? value.message : 'API 配置操作失败。'
    await refresh().catch(() => {})
  } finally { busy.value = false }
}

function edit(config?: Connection) {
  editing.value = config?.id ?? ''
  provider.value = config?.provider ?? 'Alibaba Cloud Bailian'
  purpose.value = config?.purpose === 'reranker' ? 'reranker' : config?.purpose === 'embedding' ? 'embedding' : 'vision'
  dimensions.value = (config as Connection & { dimensions?: number })?.dimensions ?? 1024
  baseUrl.value = config?.base_url ?? ''
  model.value = config?.model ?? 'qwen3.7-plus'
  timeoutSeconds.value = config?.timeout_seconds ?? 150
  enabled.value = config?.enabled ?? true
  apiKey.value = ''
}

function changePurpose() {
  if (!editing.value) {
    model.value = purpose.value === 'reranker' ? 'qwen3-rerank' : purpose.value === 'embedding' ? 'text-embedding-v4' : 'qwen3.7-plus'
    baseUrl.value = ''
  }
}

async function save() {
  await operate(async () => {
    await request(editing.value ? '/' + editing.value : '', editing.value ? 'PUT' : 'POST', {
      provider: provider.value, purpose: purpose.value, dimensions: purpose.value === 'embedding' ? dimensions.value : null, interface: 'openai_compatible',
      base_url: baseUrl.value.trim(), model: model.value.trim(), api_key: apiKey.value,
      enabled: enabled.value, timeout_seconds: timeoutSeconds.value,
    })
    apiKey.value = ''
    await refresh()
    edit()
    notice.value = '模型 API 已加密保存，请测试实际连接。'
  })
}

async function test(config: Connection) {
  await operate(async () => {
    await request('/' + config.id + '/test', 'POST')
    notice.value = config.purpose === 'reranker' ? '真实 Reranker 请求通过。' : config.purpose === 'embedding' ? '真实 Embedding 请求通过。' : '真实图片识别测试通过。'
    await refresh()
    calls.value[config.id] = await request<Call[]>('/' + config.id + '/calls')
  })
}

async function toggle(config: Connection) {
  await operate(async () => {
    await request('/' + config.id, 'PATCH', { enabled: !config.enabled })
    await refresh()
  })
}

async function remove(config: Connection) {
  if (!window.confirm(`删除 ${config.provider} / ${config.model} 配置及其已保存密钥？`)) return
  await operate(async () => {
    await request('/' + config.id, 'DELETE')
    await refresh()
    if (editing.value === config.id) edit()
  })
}

async function usage(config: Connection) {
  await operate(async () => { calls.value[config.id] = await request<Call[]>('/' + config.id + '/calls') })
}

onMounted(() => refresh().catch((value) => { error.value = String(value) }))
</script>

<template>
  <section class="vision-settings" aria-label="视觉、Embedding 与 Reranker API 管理">
    <details><summary>文本模型配置与用量</summary><button class="outline" @click="textUsage">读取已保存配置与调用记录</button><p v-if="textConfig">{{textConfig.base_url}} · {{textConfig.model}} · Key {{textConfig.key_configured?'已加密配置':'未配置'}}</p><p v-for="(call,index) in textCalls" :key="index">{{call.at}} · {{call.model}} · {{call.ok?'成功':'失败'}} · {{call.elapsed_ms}} ms · {{call.usage}}</p></details>
    <h2>视觉、Embedding 与 Reranker 模型 API</h2>
    <p class="muted">图表理解、证据向量检索与独立重排序 · OpenAI Compatible。密钥使用当前 Windows 用户的 DPAPI 加密保存。</p>
    <p v-if="error" class="notice" role="alert">{{ error }}</p>
    <p v-if="notice" role="status">{{ notice }}</p>
    <form class="vision-form" @submit.prevent="save">
      <label>服务商名称<input v-model="provider" required /></label>
      <label>模型用途<select v-model="purpose" @change="changePurpose"><option value="vision">Vision · 图片与图表</option><option value="embedding">Embedding · 文本向量</option><option value="reranker">Reranker · 证据重排序</option></select></label>
      <label v-if="purpose === 'embedding'">向量维度<input v-model.number="dimensions" type="number" min="64" max="4096" required /></label>
      <label>模型 ID<input v-model="model" required placeholder="以百炼控制台实际可用的模型 ID 为准" /></label>
      <label class="wide">OpenAI 兼容 Base URL<input v-model="baseUrl" type="url" required :placeholder="purpose === 'reranker' ? '填写百炼控制台兼容 /reranks 地址或其 Base URL' : '从百炼控制台复制当前地域的完整兼容接口地址'" /></label>
      <p v-if="purpose === 'reranker'" class="muted wide">建议 qwen3-rerank 或 qwen3.7-text-rerank，使用百炼当前地域的 OpenAI 兼容 /reranks 接口（非 gte-rerank-v2 原生接口）。保存后显式测试，测试通过且启用才参与新研究。测试和使用可能计费。</p>
      <label>API Key<input v-model="apiKey" type="password" autocomplete="new-password" :required="!editing" :placeholder="editing ? '已加密保存，留空保留现有密钥' : '在本机填写百炼 API Key'" /></label>
      <label>调用超时（秒）<input v-model.number="timeoutSeconds" type="number" min="10" max="600" required /></label>
      <label><span><input v-model="enabled" type="checkbox" /> 启用此配置</span></label>
      <div class="actions wide"><button class="primary" :disabled="busy">{{ editing ? '更新模型 API' : '保存模型 API' }}</button><button v-if="editing" class="outline" type="button" @click="edit()">取消编辑</button></div>
    </form>
    <article v-for="config in connections" :key="config.id" class="vision-config">
      <div class="result-line"><h3>{{ config.provider }} · {{ config.model }}</h3><span>{{ !config.enabled ? '已禁用' : config.status === 'connected' ? '连接测试通过' : config.status === 'error' ? '测试失败' : '待测试' }}</span></div>
      <p class="muted">{{ config.base_url }}</p><p class="muted">{{ config.purpose }} · OpenAI Compatible · API Key {{ config.key_mask }}</p>
      <p v-if="config.last_test">{{ new Date(config.last_test.at).toLocaleString() }} · {{ config.last_test.message }}</p>
      <div class="actions">
        <button class="primary" type="button" :disabled="busy || !config.enabled" @click="test(config)">{{ config.purpose === 'reranker' ? '测试 Reranker' : config.purpose === 'embedding' ? '测试 Embedding' : '测试图片识别' }}</button>
        <button class="outline" type="button" :disabled="busy" @click="edit(config)">修改配置</button>
        <button class="outline" type="button" :disabled="busy" @click="toggle(config)">{{ config.enabled ? '禁用' : '启用' }}</button>
        <button class="outline" type="button" :disabled="busy" @click="remove(config)">删除配置</button>
        <button class="outline" type="button" :disabled="busy" @click="usage(config)">查看调用用量</button>
      </div>
      <div v-if="calls[config.id]" class="usage">
        <p v-if="!calls[config.id]?.length" class="muted">暂无调用记录。</p>
        <p v-for="(call, index) in calls[config.id]" :key="index">{{ new Date(call.at).toLocaleString() }} · {{ call.ok ? '成功' : '失败' }} · {{ call.elapsed_ms }} ms · {{ Object.keys(call.usage).length ? Object.entries(call.usage).map(([key, count]) => `${key} ${count}`).join(' / ') : '供应商未返回 Token 用量' }}</p>
      </div>
    </article>
  </section>
</template>

<style scoped>
.vision-settings { margin-top: 24px; padding-top: 24px; border-top: 1px solid var(--line); }
.vision-settings > p { margin: 10px 0 16px; }
.vision-form { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; }
.vision-form input:not([type="checkbox"]) { display: block; width: 100%; margin-top: 6px; border: 1px solid var(--line); background: var(--paper); border-radius: 7px; padding: 9px 10px; font: inherit; color: var(--ink); }
.wide { grid-column: 1 / -1; }
.vision-config { padding: 18px; margin-top: 18px; border: 1px solid var(--line); border-radius: 12px; }
.vision-config p { margin: 8px 0; overflow-wrap: anywhere; }
.usage { margin-top: 12px; font-size: 13px; }
@media (max-width: 700px) { .vision-form { grid-template-columns: 1fr; } }
</style>
