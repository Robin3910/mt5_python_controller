import api from './client'
import type {
  AutoReconcileResult,
  FollowDetailResponse,
  FollowJoinPayload,
  FollowJoinResponse,
  FollowLeavePayload,
  FollowLeaveResponse,
  FollowLeaderListResponse,
  FollowLeaderVisibility,
  FollowMeResponse,
  FollowPausePayload,
  FollowPauseResponse,
} from './types'

/** 带单员列表（q 匹配用户名 / 显示名 / 主节点名 / MT5 号） */
export async function fetchLeaders(q = '', window = '30d'): Promise<FollowLeaderListResponse> {
  const { data } = await api.get<FollowLeaderListResponse>('/api/follow/leaders', {
    params: { ...(q ? { q } : {}), window },
  })
  return data
}

export async function setLeaderVisibility(leaderUserId: number, visible: boolean): Promise<FollowLeaderVisibility> {
  const { data } = await api.patch<FollowLeaderVisibility>(`/api/follow/leaders/${leaderUserId}/visibility`, { visible })
  return data
}

/** 带单员详情：可跟单分组 + 我可用于跟单的节点 */
export async function fetchLeaderDetail(
  leaderUserId: number,
  window = '30d',
): Promise<FollowDetailResponse> {
  const { data } = await api.get<FollowDetailResponse>(
    `/api/follow/leaders/${leaderUserId}`,
    { params: { window } },
  )
  return data
}

/** 我的跟单（按带单员聚合） */
export async function fetchMyFollowings(): Promise<FollowMeResponse> {
  const { data } = await api.get<FollowMeResponse>('/api/follow/me')
  return data
}

export async function setMyFollowState(relations: { group_id: string; node_id: string }[], paused: boolean) {
  const { data } = await api.post<{ changed: number }>('/api/follow/me/state', { relations, paused })
  return data.changed
}

/** 提交跟单申请；需要带单员审核后生效。 */
export async function joinFollow(payload: FollowJoinPayload): Promise<FollowJoinResponse> {
  const { data } = await api.post<FollowJoinResponse>('/api/follow/join', payload)
  return data
}

/** 移出跟单（带单员已被撤销能力时也能移出，用于自行清理） */
export async function leaveFollow(payload: FollowLeavePayload): Promise<FollowLeaveResponse> {
  const { data } = await api.post<FollowLeaveResponse>('/api/follow/leave', payload)
  return data
}

/**
 * 暂停 / 恢复【带单】市场对外接单。
 *
 * 暂停后：新客户无法加入跟单分组；新信号只发主节点。
 * 已有跟单关系与在跑任务**不动** —— 等跟单员自行移出。
 * 只影响带单市场（趋势 / 网格），AI 市场用 setAiFollowPaused。
 */
export async function setFollowPaused(payload: FollowPausePayload): Promise<FollowPauseResponse> {
  const { data } = await api.post<FollowPauseResponse>('/api/follow/pause', payload)
  return data
}

/**
 * 自动自跟单对账：把本人的非主节点补建成其带单源分组的跟单成员。
 *
 * 正常情况下**不需要**手动调用 —— 节点开通 / 建分组 / 换主节点会自动对账。
 * 这个接口用于「想立刻补齐」的场景，幂等，重复调用无副作用。
 */
export async function autoReconcile(userId?: number): Promise<AutoReconcileResult> {
  const { data } = await api.post<AutoReconcileResult>('/api/follow/auto-reconcile', {
    ...(userId != null ? { user_id: userId } : {}),
  })
  return data
}
