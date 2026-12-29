<script setup lang="ts">
import {ref,onMounted} from 'vue'
const services=ref<Record<string,unknown>[]>([]),busy=ref(false),error=ref(''),logs=ref<string[]>([])
async function refresh(){busy.value=true;try{const r=await fetch('/api/services');if(!r.ok)throw new Error('服务检测失败');services.value=await r.json()}catch(e){error.value=String(e)}finally{busy.value=false}}
async function showLogs(){try{const r=await fetch('/api/services/grobid/logs');const d=await r.json();if(!r.ok)throw new Error(d.detail);logs.value=d.lines}catch(e){error.value=String(e)}}
onMounted(refresh)
</script>
<template><section aria-label="服务管理"><h2>服务管理</h2><p class="muted">只读检测，不退出 Docker Desktop、不修改凭据、不启动或删除容器。</p><button class="outline" :disabled="busy" @click="refresh">{{busy?'检测中…':'检测服务状态'}}</button><p v-if="error" role="alert">{{error}}</p><article v-for="s in services" :key="String(s.id)" class="result-block"><h3>{{s.id}}</h3><p>安装：{{s.installed===true?'已检测到':s.installed===false?'未检测到':'未确认'}} · 运行：{{s.running===true?'运行中':s.running===false?'未运行':'未确认'}}</p><p v-if="s.login_message">{{s.login_message}}</p><p v-if="s.version">{{s.version}}</p><p v-if="s.image">镜像 {{s.image}} · 容器 {{s.state}}</p><p v-if="s.health_url">{{s.health_url}} · {{s.connected?'健康检查通过':'未通过健康检查'}}</p><p v-if="s.ports">{{s.ports}}</p><p v-if="s.message">{{s.message}}</p><button v-if="s.id==='grobid'" class="outline" @click="showLogs">读取最近日志</button></article><pre v-if="logs.length">{{logs.join('\n')}}</pre></section></template>
