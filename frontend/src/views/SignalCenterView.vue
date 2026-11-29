<script setup lang="ts">
// **AI 信号管理中心**（原型复刻版）
//
// 单页多区块看板，1:1 对齐原型（灵光闪应用原型【我的】→【AI信号管理中心】）：
//   页头 → 口径说明 → 4 指标卡 → 信号质量总览（等级环形图 + 区间堆叠条 +
//   类型质量对比 + 质量 TOP5）→ 周期质量总览 → 马丁止盈分布 → 信号明细表
//
// 旧版的【概览 / 信号流 / 节点命中 / 策略任务 / 时延】**已移除**（原型没有、用户不要）；
// 旧版的【绩效】**保留在 `SignalCenterLegacyView.vue`**（暂时不挂路由，未来可恢复）。
//
// 旧版的【路由】tab（自动路由规则）**已迁到这里**：页头内加一级视图切换
// （看板 / 路由规则）。路由规则是**配置**，不看时间窗口，所以独立成一个视图，
// 不与看板的联动筛选混用。
//
// 设计与口径：`docs/superpowers/specs/2026-11-13-ai-signal-center-prototype-design.md`
import { computed, onActivated, ref, watch } from 'vue'
import AiKpiRow from '@/components/signal-center/ai/AiKpiRow.vue'
import AiPageHeader from '@/components/signal-center/ai/AiPageHeader.vue'
import AiSignalTable from '@/components/signal-center/ai/AiSignalTable.vue'
import MartingaleTpDistribution from '@/components/signal-center/ai/MartingaleTpDistribution.vue'
import QualityOverview from '@/components/signal-center/ai/QualityOverview.vue'
import TimeframeQuality from '@/components/signal-center/ai/TimeframeQuality.vue'
import RouteRulePanel from '@/components/signal-center/RouteRulePanel.vue'
import { useHubStore } from '@/stores/hub'
import type {
  AiSignalList,
  AiSignalOverview,
  AiTpDistribution,
  SignalCenterQuery,
} from '@/api/types'

const hub = useHubStore()

/** 页头内的一级视图切换：看板（统计） / 路由规则（配置） */
type ViewKey = 'board' | 'routing'
const view = ref<ViewKey>('board')

/** 顶部窗口选择（原型「当前档位」） */
const windowKey = ref('30d')
const query = computed<SignalCenterQuery>(() => ({ window: windowKey.value }))

const WINDOWS: { key: string; label: string }[] = [
  { key: '7d', label: '近 7 天' },
  { key: '30d', label: '近 30 天' },
  { key: '90d', label: '近 90 天' },
  { key: 'all', label: '全部' },
]

const overview = ref<AiSignalOverview | null>(null)
const tpDist = ref<AiTpDistribution | null>(null)
const list = ref<AiSignalList | null>(null)

const loading = ref(false)
const loadingList = ref(false)

// —— 联动筛选（点击周期卡 / 类型卡 / 止盈档位 → 过滤明细表）——
const linkedTimeframe = ref<string | null>(null)
/** 选中的**业务分类**（结构分析 = ob + fvg + pdz），后端按分类展开成 IN 过滤 */
const linkedGroup = ref<string | null>(null)
const linkedLevel = ref<number | null>(null)

const page = ref(1)
const pageSize = ref(10)

/** 联动筛选写进查询条件 */
const listQuery = computed<SignalCenterQuery>(() => ({
  ...query.value,
  timeframe: linkedTimeframe.value ?? undefined,
}))

const scopeLabel = computed(() =>
  WINDOWS.find((w) => w.key === windowKey.value)?.label ?? '全部',
)

const updatedAt = computed(() => overview.value?.updated_at ?? null)

async function loadOverview(): Promise<void> {
  loading.value = true
  try {
    const [ov, dist] = await Promise.all([
      hub.fetchAiSignalOverview(query.value),
      hub.fetchAiTpDistribution(query.value),
    ])
    overview.value = ov
    tpDist.value = dist
  } finally {
    loading.value = false
  }
}

async function loadList(): Promise<void> {
  loadingList.value = true
  try {
    list.value = await hub.fetchAiSignals({
      query: listQuery.value,
      page: page.value,
      page_size: pageSize.value,
      tp_level: linkedLevel.value,
      type_group: linkedGroup.value,
    })
  } finally {
    loadingList.value = false
  }
}

/** 联动筛选一变 → 回到第一页重拉明细 */
function resetAndLoad(): void {
  page.value = 1
  void loadList()
}

watch(windowKey, async () => {
  await loadOverview()
  resetAndLoad()
})

watch([linkedTimeframe, linkedGroup, linkedLevel], resetAndLoad)

function onTypeSelect(group: string | null): void {
  linkedGroup.value = group
}

function onTimeframeSelect(key: string | null): void {
  linkedTimeframe.value = key
}

function onLevelSelect(level: number | null): void {
  linkedLevel.value = level
}

function clearFilters(): void {
  linkedTimeframe.value = null
  linkedGroup.value = null
  linkedLevel.value = null
}

function onPageSize(size: number): void {
  pageSize.value = size
  resetAndLoad()
}

async function refreshAll(): Promise<void> {
  // 路由规则视图：刷的是规则列表（不是看板数据）
  if (view.value === 'routing') {
    await hub.fetchRouteRules()
    return
  }
  await loadOverview()
  await loadList()
}

onActivated(async () => {
  // 路由规则面板要靠 hub.groups 回显目标分组名 / 在编辑器里选分组，先把分组拉回来
  await hub.fetchGroups()
  if (view.value !== 'routing') await refreshAll()
})
</script>

<template>
  <div class="pf-page sc-page">
    <!-- 页头（含视图切换条） -->
    <AiPageHeader
      :scope-label="scopeLabel"
      :updated-at="updatedAt"
      :loading="loading"
      :scope="view === 'board' ? overview?.scope : undefined"
      @refresh="refreshAll"
    >
      <template #nav>
        <div class="pf-tabs" style="margin-top: 10px">
          <button
            type="button"
            class="pf-tab"
            :class="{ active: view === 'board' }"
            @click="view = 'board'"
          >
            看板
          </button>
          <button
            type="button"
            class="pf-tab"
            :class="{ active: view === 'routing' }"
            @click="view = 'routing'"
          >
            路由规则
          </button>
        </div>
      </template>
    </AiPageHeader>

    <!-- 看板视图（统计） -->
    <div v-if="view === 'board'" class="sc-view">
      <!-- 窗口档位 -->
      <div class="pf-seg">
        <button
          v-for="w in WINDOWS"
          :key="w.key"
          type="button"
          class="pf-seg-item"
          :class="{ active: windowKey === w.key }"
          @click="windowKey = w.key"
        >
          {{ w.label }}
        </button>
      </div>

      <!-- 四个指标卡 -->
      <AiKpiRow :kpi="overview?.kpi ?? null" />

      <!-- 信号质量总览（原型复刻：等级环形图 + 区间堆叠条 + 类型对比 + 质量 TOP5） -->
      <QualityOverview
        :reliability="overview?.reliability ?? []"
        :score-buckets="overview?.score_buckets ?? []"
        :by-type="overview?.by_type ?? []"
        :top-signals="overview?.top_signals ?? []"
        :avg-quality="overview?.kpi?.avg_quality ?? 0"
        :selected-group="linkedGroup"
        :loading="loading"
        @select="onTypeSelect"
      />

      <!-- 周期质量总览 -->
      <TimeframeQuality
        :rows="overview?.by_timeframe ?? []"
        :selected="linkedTimeframe"
        :loading="loading"
        @select="onTimeframeSelect"
      />

      <!-- 马丁止盈分布 -->
      <MartingaleTpDistribution
        :dist="tpDist"
        :selected-level="linkedLevel"
        :loading="loading"
        @select="onLevelSelect"
      />

      <!-- 信号明细 -->
      <AiSignalTable
        :list="list"
        :loading="loadingList"
        :selected-timeframe="linkedTimeframe"
        :selected-group="linkedGroup"
        :selected-level="linkedLevel"
        :page-size="pageSize"
        @page="(p) => { page = p; void loadList() }"
        @page-size="onPageSize"
        @clear-filter="clearFilters"
      />

      <!-- 页脚口径 -->
      <p v-if="list?.scope" class="ai-footer">{{ list.scope }}</p>
    </div>

    <!-- 路由规则视图（配置）：原样复用旧页【路由】tab 的面板 -->
    <div v-if="view === 'routing'" class="sc-view">
      <RouteRulePanel />
    </div>
  </div>
</template>

<style scoped>
.sc-page {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

/**
 * 视图容器：看板 / 路由规则各自成一块。
 * 必须是 flex + gap —— 否则各张 pf-card 之间会贴在一起（gap 只作用在直接子级上）。
 */
.sc-view {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
</style>
