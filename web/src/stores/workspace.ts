import { defineStore } from 'pinia'
import { shallowRef } from 'vue'
import { api, ApiError, checked, errorText } from '../api'
import type { Project, User } from '../api'
import female from '../assets/admin-female.webp'
import male from '../assets/admin-male.webp'
import { useAgents } from './agents'
import { useProjectPreviewStore } from './projectPreview'

export const adminAvatars = {
  male: { src: male, label: '男头像' },
  female: { src: female, label: '女头像' },
}
type Avatar = keyof typeof adminAvatars
const avatarKey = 'bugpilot.adminAvatar'

function loadAvatar(): Avatar {
  try {
    return localStorage.getItem(avatarKey) === 'female' ? 'female' : 'male'
  } catch {
    return 'male'
  }
}

export const useWorkspace = defineStore('workspace', () => {
  const user = shallowRef<User>()
  const adminAvatar = shallowRef(loadAvatar())
  const firstRun = shallowRef(false)
  const sessionLoading = shallowRef(true)
  const sessionError = shallowRef('')
  const loginError = shallowRef('')
  const signingIn = shallowRef(false)
  const projects = shallowRef<Project[]>([])
  const projectsLoaded = shallowRef(false)
  const projectsLoading = shallowRef(false)
  const projectsFetching = shallowRef(false)
  const projectsError = shallowRef('')
  const logoutError = shallowRef('')
  const signingOut = shallowRef(false)
  let projectRequest = 0
  let projectLoad: Promise<Project[] | undefined> | undefined

  function selectAvatar(avatar: Avatar) {
    adminAvatar.value = avatar
    try {
      localStorage.setItem(avatarKey, avatar)
      return true
    } catch {
      return false
    }
  }

  function forgetSession() {
    user.value = undefined
    projectRequest++
    projectLoad = undefined
    projects.value = []
    projectsLoaded.value = false
    projectsLoading.value = false
    projectsFetching.value = false
    projectsError.value = ''
    useAgents().clear()
    useProjectPreviewStore().clear()
  }

  function loadProjects({ reusePending = false, silent = false } = {}) {
    if (reusePending && projectLoad) return projectLoad
    const load = fetchProjects(silent).finally(() => {
      if (projectLoad === load) projectLoad = undefined
    })
    projectLoad = load
    return load
  }

  async function fetchProjects(silent = false) {
    if (!user.value) return
    const request = ++projectRequest
    projectsFetching.value = true
    if (!silent || !projectsLoaded.value) projectsLoading.value = true
    projectsError.value = ''
    try {
      const data = await checked(api.GET('/api/projects', { signal: AbortSignal.timeout(25_000) }))
      if (request !== projectRequest) return
      projects.value = data
      projectsLoaded.value = true
      return data
    } catch (error) {
      if (request === projectRequest) projectsError.value = errorText(error)
    } finally {
      if (request === projectRequest) {
        projectsLoading.value = false
        projectsFetching.value = false
      }
    }
  }

  async function restore() {
    sessionLoading.value = true
    firstRun.value = false
    sessionError.value = ''
    try {
      const session = api.GET('/api/me', { signal: AbortSignal.timeout(25_000) })
      user.value = (await checked(session)) ?? undefined
      firstRun.value =
        !user.value && (await session).response.headers.get('X-BugPilot-First-Run') === '1'
      void loadProjects()
    } catch (error) {
      if (!(error instanceof ApiError && error.status === 401))
        sessionError.value = errorText(error)
    } finally {
      sessionLoading.value = false
    }
  }

  async function login(code: string) {
    if (signingIn.value) return
    signingIn.value = true
    loginError.value = ''
    try {
      user.value = await checked(api.POST('/api/login', { body: { code } }))
      firstRun.value = false
      void loadProjects()
    } catch (error) {
      loginError.value = errorText(error)
    } finally {
      signingIn.value = false
    }
  }

  async function logout() {
    if (signingOut.value) return
    signingOut.value = true
    logoutError.value = ''
    try {
      await checked(api.POST('/api/logout'))
      forgetSession()
    } catch (error) {
      logoutError.value = errorText(error)
    } finally {
      signingOut.value = false
    }
  }

  function expire() {
    forgetSession()
    loginError.value = '登录已失效，请重新输入邀请码。'
  }

  return {
    user,
    adminAvatar,
    selectAvatar,
    firstRun,
    sessionLoading,
    sessionError,
    loginError,
    signingIn,
    projects,
    projectsLoaded,
    projectsLoading,
    projectsFetching,
    projectsError,
    logoutError,
    signingOut,
    restore,
    login,
    logout,
    expire,
    loadProjects,
  }
})
