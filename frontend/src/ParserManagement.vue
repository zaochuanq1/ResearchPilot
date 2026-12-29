<script setup lang="ts">
import {ref,onMounted} from 'vue'
type Config={engine:string;enabled:boolean;primary:boolean;python_executable:string;base_url:string;allow_remote:boolean;timeout_seconds:number;model_dir?:string;config_file?:string;pipeline?:string;installed?:boolean;version?:string;installation_path?:string;model_status?:string;native_test?:{ok:boolean;elapsed_seconds:number};functional_test?:{ok:boolean;elapsed_seconds:number;error?:string};last_probe?:{ok:boolean;state:string;message:string;version?:string};last_run?:{ok:boolean;status:string;segment_count?:number;error?:string}}
const configs=ref<Config[]>([]),busy=ref(''),error=ref(''),notice=ref('')
const papers=ref<{id:string;title:string;full_text:string}[]>([]),paperId=ref('')
async function api(path='',method='GET',body?:unknown){const r=await fetch(path ? '/api/parsers'+path : '/api/tools',{method,headers:{'Content-Type':'application/json'},body:body===undefined?undefined:JSON.stringify(body)});const data=await r.json();if(!r.ok)throw new Error(typeof data.detail==='string'?data.detail:'解析配置失败');return data}
async function refresh(){configs.value=await api()}
async function operate(engine:string,action:()=>Promise<void>){busy.value=engine;error.value=notice.value='';try{await action()}catch(e){error.value=e instanceof Error?e.message:String(e)}finally{busy.value=''}}
async function save(c:Config){await operate(c.engine,async()=>{await api('/'+c.engine,'PUT',{enabled:c.enabled,primary:c.primary,python_executable:c.python_executable,base_url:c.base_url,allow_remote:c.allow_remote,timeout_seconds:c.timeout_seconds,model_dir:c.model_dir??'',config_file:c.config_file??'',pipeline:c.pipeline??'standard'});await refresh();notice.value='解析配置已保存；依赖检测和真实 PDF 验证分别记录。'})}
async function probe(c:Config){await operate(c.engine,async()=>{await api('/'+c.engine+'/probe','POST');await refresh()})}
async function test(c:Config){await operate(c.engine,async()=>{const r=await fetch(c.engine==='pymupdf'?'/api/tools/pymupdf/test':`/api/papers/${paperId.value}/parse-with`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(c.engine==='pymupdf'?{paper_id:paperId.value}:{engine:c.engine})});const data=await r.json();if(!r.ok)throw new Error(data.detail??'解析未完成');notice.value=`${c.engine} 实际测试完成：${data.segment_count??data.pages} ${data.segment_count?'条证据':'页'}，耗时 ${data.elapsed_ms??0} ms。`;await refresh()})}
onMounted(async()=>{try{await refresh();papers.value=(await (await fetch('/api/papers')).json()).filter((p:{full_text:string})=>['available','indexed','needs_ocr'].includes(p.full_text));paperId.value=papers.value[0]?.id??''}catch(e){error.value=String(e)}})
</script>
<template>
  <section aria-label="工具管理"><h2>工具管理</h2><p class="muted">按需使用，重型模型串行执行。安装检查通过不代表真实论文解析已通过。原始 PDF 和历史证据会保留。</p><label>单独测试使用的真实论文<select v-model="paperId"><option v-for="p in papers" :key="p.id" :value="p.id">{{p.title}}</option></select></label>
    <p v-if="error" role="alert">{{error}}</p><p v-if="notice" role="status">{{notice}}</p>
    <form v-for="c in configs" :key="c.engine" class="result-block" @submit.prevent="save(c)"><h3>{{c.engine}}</h3>
      <p>{{c.version??'版本未检测'}} · {{c.installed===true?'已安装':c.installed===false?'未检测到安装':'服务型工具'}} · {{c.installation_path}}</p><p v-if="c.functional_test">独立真实样本测试：{{c.functional_test.ok?'调用完成（质量限制见测试报告）':c.functional_test.error}} · {{c.functional_test.elapsed_seconds}}秒</p>
      <p v-if="c.native_test">Docling 原生管线实测：{{c.native_test.ok?'完成':'失败'}}，{{c.native_test.elapsed_seconds}} 秒；不代表增强布局和表格管线通过。</p>
      <p>{{c.last_run?.ok?'已完成真实 PDF 解析':c.last_probe?.message ?? '尚未检测依赖或服务'}}</p><p v-if="c.last_run && !c.last_run.ok">上次运行：{{c.last_run.status}} · {{c.last_run.error}}</p>
      <template v-if="c.engine!=='pymupdf'">
      <label><input v-model="c.enabled" type="checkbox" /> 启用</label><label><input v-model="c.primary" type="checkbox" /> 作为自动解析主工具</label>
      <template v-if="c.engine==='grobid'"><label>服务地址<input v-model="c.base_url" type="url" placeholder="http://127.0.0.1:8070" /></label><label><input v-model="c.allow_remote" type="checkbox" /> 允许向配置的远程服务发送 PDF（仅远程服务需要）</label></template>
      <label v-else>隔离 Python 路径<input v-model="c.python_executable" placeholder="留空使用 data/services/工具名/.venv/Scripts/python.exe" /></label>
      <label v-if="c.engine!=='grobid'">模型目录<input v-model="c.model_dir" placeholder="已有本地模型目录" /></label><p v-if="c.model_status">模型文件状态：{{c.model_status}}</p>
      <label v-if="c.engine==='mineru'">现有 MinerU 配置文件<input v-model="c.config_file" /></label><label v-if="c.engine==='docling'">Docling 管线<select v-model="c.pipeline"><option value="standard">增强布局/表格（需要权重）</option><option value="native">原生解析（不需要权重）</option></select></label>
      <label>超时（秒）<input v-model.number="c.timeout_seconds" type="number" min="30" max="3600" /></label><div class="actions"><button :disabled="!!busy" class="outline">保存配置</button><button type="button" class="outline" :disabled="!!busy" @click="probe(c)">{{busy===c.engine?'操作中…':'检测依赖 / 服务'}}</button></div>
      </template><button type="button" class="outline" :disabled="!!busy||!paperId||(!c.enabled&&c.engine!=='pymupdf')" @click="test(c)">单独执行真实 PDF 测试</button>
    </form>
  </section>
</template>
