<script setup lang="ts">
import { provide, shallowReactive, shallowReadonly, watch, type VNode } from 'vue'
import { routeLocationKey, type RouteLocationNormalizedLoaded } from 'vue-router'

const props = defineProps<{ view: VNode; route: RouteLocationNormalizedLoaded }>()
const route = shallowReactive({ ...props.route })

// 缓存中的详情页只能读取自己的参数和查询条件。
provide(routeLocationKey, shallowReadonly(route))
watch(() => props.route, (next) => Object.assign(route, next), { flush: 'sync' })
</script>

<template>
  <component :is="view" />
</template>
