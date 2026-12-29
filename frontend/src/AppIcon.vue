<script setup lang="ts">
withDefaults(defineProps<{ name: string; size?: number }>(), { size: 18 })
const paths: Record<string, string> = {
  home: 'M3 10 12 3l9 7v10a1 1 0 0 1-1 1h-5v-7H9v7H4a1 1 0 0 1-1-1Z',
  projects: 'M3 7V5a1 1 0 0 1 1-1h5l2 3h9a1 1 0 0 1 1 1v11a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1Z',
  library: 'M4 4h4v16H4Zm7 0h4v16h-4Zm7 1 3 14-3 1-3-14',
  tasks: 'M8 5h12M8 12h12M8 19h12M3 5h1M3 12h1M3 19h1',
  reports: 'M5 3h9l5 5v13H5Zm9 0v6h5M8 13h8M8 17h6',
  api: 'M8 8 4 12l4 4m8-8 4 4-4 4M14 4l-4 16',
  mcp: 'M7 3v5m10-5v5M5 8h14v4a7 7 0 0 1-14 0Zm7 11v3',
  settings: 'M12 3v3m0 12v3M3 12h3m12 0h3M5.5 5.5l2 2m9 9 2 2m-13 0 2-2m9-9 2-2M16 12a4 4 0 1 1-8 0 4 4 0 0 1 8 0Z',
  sources: 'M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0ZM3 12h18M12 3c5 5 5 13 0 18-5-5-5-13 0-18Z',
  plus: 'M12 5v14M5 12h14',
  arrow: 'M5 12h14m-5-5 5 5-5 5',
  collapse: 'M4 4h16v16H4Zm5 0v16m7-12-4 4 4 4',
  search: 'M17 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0Zm-1 6 5 5',
  clock: 'M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0Zm-9-5v5l3 2',
  check: 'm5 12 4 4L19 6',
  refresh: 'M20 7v5h-5M4 17v-5h5M5 8a7 7 0 0 1 12-3l3 3M4 16l3 3a7 7 0 0 0 12-3',
  file: 'M5 3h9l5 5v13H5Zm9 0v6h5',
  alert: 'm12 3 10 18H2Zm0 6v5m0 3v1',
}
</script>

<template><svg :width="size" :height="size" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path :d="paths[name] ?? paths.file" /></svg></template>
