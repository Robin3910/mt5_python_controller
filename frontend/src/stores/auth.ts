import { defineStore } from 'pinia'
import api from '@/api/client'
import type {
  MeInfo,
  PhoneRebindPayload,
  PhoneRebindResult,
  PhoneRebindTarget,
  PhoneRebindTicketResult,
  PhoneRegisterPayload,
  PhoneRegisterResult,
  ProfileUpdate,
  SmsPurpose,
  SmsStatus,
  SmsVerifyResult,
} from '@/api/types'

interface AuthState {
  token: string
  pageCacheVersion: number
  /** 当前登录用户（角色 / 菜单）；换 token 或退出时清空，由路由守卫按需拉取 */
  me: MeInfo | null
}

export interface LoginResult {
  requires2fa: boolean
  loginToken?: string
}

/** 短信服务可用性（前端据此隐藏验证码入口）；null = 还没查过 */
let smsStatusCache: SmsStatus | null = null

// 登录态：token 持久化在 localStorage，刷新页面后仍保持登录
export const useAuthStore = defineStore('auth', {
  state: (): AuthState => ({ token: localStorage.getItem('token') || '', me: null, pageCacheVersion: 0 }),
  getters: {
    isAuthed: (s): boolean => !!s.token,
    /** 超级管理员：可见全部数据与管理员操作（前端只做显示控制，拦截在后端） */
    isAdmin: (s): boolean => !!s.me?.is_admin,
    /** 是否拥有某菜单；未拉到用户信息前一律视为没有 */
    hasMenu: (s) => (code: string): boolean => !!s.me && s.me.menus.includes(code),
    /** 是否拥有某能力；未拉到用户信息前一律视为没有。管理员永远返回 true。 */
    hasCapability: (s) => (cap: string): boolean =>
      !!s.me?.is_admin || (!!s.me && s.me.capabilities?.includes(cap)) || false,
    /** 能否使用 AI 智能加仓策略（tpl_1） */
    canUseAiStrategy: (s): boolean => s.me?.is_admin || (!!s.me && s.me.capabilities?.includes('ai_strategy')) || false,
    /** 能否作为带单员对外接单（follow_leader 能力）；跟单方向默认人人可做，不看这里 */
    canBeFollowLeader: (s): boolean =>
      s.me?.is_admin || (!!s.me && s.me.capabilities?.includes('follow_leader')) || false,
  },
  actions: {
    setToken(token: string): void {
      this.token = token
      this.me = null
      localStorage.setItem('token', token)
    },
    async fetchMe(): Promise<MeInfo> {
      const { data } = await api.get<MeInfo>('/api/me')
      this.me = data
      return data
    },
    /**
     * 个人中心自助修改资料（只改自己）。
     *
     * 成功后把服务端返回的最新 `me` 合并回本地 —— 接口直接回 `MeOut`，
     * 所以这里不用再发一次 GET，也就不会出现「保存成功但页面还是旧值」。
     */
    async updateProfile(payload: ProfileUpdate): Promise<MeInfo> {
      const { data } = await api.patch<MeInfo>('/api/me/profile', payload)
      this.me = data
      return data
    },
    async login(username: string, password: string): Promise<LoginResult> {
      const { data } = await api.post('/api/login', { username, password })
      if (data.requires_2fa) {
        return { requires2fa: true, loginToken: data.login_token }
      }
      this.setToken(data.token)
      return { requires2fa: false }
    },
    async login2fa(loginToken: string, totpCode: string): Promise<void> {
      const { data } = await api.post('/api/login/2fa', {
        login_token: loginToken,
        totp_code: totpCode,
      })
      this.setToken(data.token)
    },
    logout(): void {
      this.token = ''
      this.me = null
      localStorage.removeItem('token')
    },
    async changePassword(currentPassword: string, newPassword: string): Promise<void> {
      await api.post('/api/change-password', {
        current_password: currentPassword,
        new_password: newPassword,
      })
    },
    async fetch2faStatus(): Promise<{ enabled: boolean; bound: boolean; pending_setup: boolean }> {
      const { data } = await api.get('/api/2fa/status')
      return data
    },
    async setup2fa(): Promise<{ secret: string; otpauth_uri: string; qr_data_uri: string }> {
      const { data } = await api.post('/api/2fa/setup')
      return data
    },
    async confirm2fa(totpCode: string): Promise<void> {
      await api.post('/api/2fa/confirm', { totp_code: totpCode })
    },
    async enable2fa(totpCode: string): Promise<void> {
      await api.post('/api/2fa/enable', { totp_code: totpCode })
    },
    async disable2fa(password: string, totpCode?: string): Promise<void> {
      await api.post('/api/2fa/disable', { password, totp_code: totpCode || undefined })
    },
    async reset2fa(password: string, totpCode?: string): Promise<void> {
      await api.post('/api/2fa/reset', { password, totp_code: totpCode || undefined })
    },

    // ----------------- 手机号注册 / 验证码登录 -----------------
    /** 短信服务是否可用；未配置或已关闭时前端隐藏验证码入口。 */
    async fetchSmsStatus(force = false): Promise<SmsStatus> {
      if (smsStatusCache && !force) return smsStatusCache
      try {
        const { data } = await api.get<SmsStatus>('/api/auth/sms/status')
        smsStatusCache = data
        return data
      } catch {
        // 接口不可用（含 404）视为未配置
        const fallback: SmsStatus = {
          enabled: false,
          require_approval: true,
          code_ttl_seconds: 300,
          send_interval_seconds: 60,
          captcha_enabled: false,
          captcha_prefix: '',
          captcha_scene_id: '',
          captcha_encrypted: false,
        }
        smsStatusCache = fallback
        return fallback
      }
    },
    /**
     * 发送验证码；返回有效期与重发冷却（秒）。
     *
     * 人机验证是**自适应**的：默认直接放行；服务端判定有风险时返回 428，
     * 前端据此弹滑块，带 captchaVerifyParam 重试。
     */
    async sendSmsCode(
      phone: string,
      purpose: SmsPurpose,
      captchaVerifyParam?: string,
    ): Promise<{ expire_in: number; cooldown: number }> {
      const payload: Record<string, unknown> = { phone, purpose }
      if (captchaVerifyParam) payload.captcha_verify_param = captchaVerifyParam
      const { data } = await api.post('/api/auth/sms/send', payload)
      return { expire_in: data.expire_in, cooldown: data.cooldown }
    },
    /**
     * 校验验证码；通过则返回「手机号已验证」票据 + 下一步走向。
     *
     * next_action 由服务端根据该号码是否已注册决定：
     * - login            已注册且已启用
     * - register         未注册（前端可直接进注册第二步，不用再收码）
     * - pending_approval 已注册但待审核
     */
    async verifySmsCode(phone: string, code: string, purpose: SmsPurpose): Promise<SmsVerifyResult> {
      const { data } = await api.post<SmsVerifyResult>('/api/auth/sms/verify', {
        phone,
        code,
        purpose,
      })
      return data
    },
    /**
     * 获取人机验证的场景凭据。
     *
     * 加密模式（服务端配了 ekey）：返回一次性短效的 EncryptedSceneId，
     * 明文 SceneId 不下发 —— SceneId 明文进 JS 的话谁都能白嫖额度。
     * 非加密模式：返回明文 SceneId，encrypted 为空串。
     */
    async fetchCaptchaScene(): Promise<{ sceneId: string; encrypted: string }> {
      try {
        const { data } = await api.get<{ scene_id: string; encrypted_scene_id: string }>(
          '/api/auth/sms/captcha-scene',
        )
        return { sceneId: data.scene_id || '', encrypted: data.encrypted_scene_id || '' }
      } catch {
        return { sceneId: '', encrypted: '' }
      }
    },
    /** 手机号注册；待审核时 pending_approval=true 且没有 token */
    async registerByPhone(payload: PhoneRegisterPayload): Promise<PhoneRegisterResult> {
      const { data } = await api.post<PhoneRegisterResult>('/api/auth/register', payload)
      if (data.token) this.setToken(data.token)
      return data
    },
    /** 验证码登录；2FA 用户返回 requires2fa + loginToken（复用现有 2FA 分支） */
    async loginBySms(phone: string, code?: string, ticket?: string): Promise<LoginResult> {
      const payload: Record<string, unknown> = { phone }
      if (code) payload.code = code
      if (ticket) payload.ticket = ticket
      const { data } = await api.post('/api/auth/sms/login', payload)
      if (data.requires_2fa) {
        return { requires2fa: true, loginToken: data.login_token }
      }
      this.setToken(data.token)
      return { requires2fa: false }
    },

    // ----------------- 自助改绑手机号 -----------------
    /**
     * 发送改绑验证码。
     *
     * target='new' → 码发到新号（验证新号所有权）；
     * target='old' → 码发到当前绑定的旧号（验证本人身份）。
     *
     * 走**改绑专属接口**而不是公开的 /api/auth/sms/send —— 后者无鉴权，
     * 带不进「按账号」的改绑发码配额。
     *
     * target='old' 时不用传 phone：旧号由服务端按当前绑定号码取（前端只拿
     * 得到脱敏号，不该让前端持有明文）。
     */
    async sendRebindCode(
      target: PhoneRebindTarget,
      phone: string,
      captchaVerifyParam?: string,
    ): Promise<{ expire_in: number; cooldown: number }> {
      const payload: Record<string, unknown> = { target }
      if (target === 'new' && phone) payload.phone = phone
      if (captchaVerifyParam) payload.captcha_verify_param = captchaVerifyParam
      const { data } = await api.post('/api/me/phone/send-code', payload)
      return { expire_in: data.expire_in, cooldown: data.cooldown }
    },
    /** 校验新号验证码 → 换发改绑票据（绑定 uid + 新号，10 分钟有效） */
    async verifyRebindNewPhone(phone: string, code: string): Promise<PhoneRebindTicketResult> {
      const { data } = await api.post<PhoneRebindTicketResult>('/api/me/phone/verify-new', {
        phone,
        code,
      })
      return data
    },
    /** 最终提交改绑；成功后刷新 me（列表里的号码即时更新） */
    async rebindPhone(payload: PhoneRebindPayload): Promise<PhoneRebindResult> {
      const { data } = await api.post<PhoneRebindResult>('/api/me/phone/rebind', payload)
      await this.fetchMe()
      return data
    },
  },
})
