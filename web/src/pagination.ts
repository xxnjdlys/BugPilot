import type { LocationQueryValue } from 'vue-router'

export const PAGE_SIZES = [10, 50, 100] as const
export type PageSize = (typeof PAGE_SIZES)[number]
export const DEFAULT_PAGE_SIZE: PageSize = 10
export const MAX_ISSUE_PAGE = 10_000

export type PageItem = number | 'ellipsis-start' | 'ellipsis-end'

function firstQueryValue(value: LocationQueryValue | LocationQueryValue[] | undefined): string {
  const raw = Array.isArray(value) ? value[0] : value
  return typeof raw === 'string' ? raw.trim() : ''
}

export function isPageSize(value: number): value is PageSize {
  return (PAGE_SIZES as readonly number[]).includes(value)
}

export function parsePage(value: LocationQueryValue | LocationQueryValue[] | undefined): number {
  const text = firstQueryValue(value)
  if (!/^\d+$/.test(text)) return 1
  const parsed = Number(text)
  return Number.isSafeInteger(parsed) && parsed >= 1 && parsed <= MAX_ISSUE_PAGE ? parsed : 1
}

export function parsePageSize(
  value: LocationQueryValue | LocationQueryValue[] | undefined,
): PageSize {
  const text = firstQueryValue(value)
  if (!/^\d+$/.test(text)) return DEFAULT_PAGE_SIZE
  const parsed = Number(text)
  return isPageSize(parsed) ? parsed : DEFAULT_PAGE_SIZE
}

export function paginationQuery(
  page: number,
  pageSize: PageSize,
): { page?: string; size?: string } {
  return {
    ...(page > 1 && { page: String(page) }),
    ...(pageSize !== DEFAULT_PAGE_SIZE && { size: String(pageSize) }),
  }
}

/** 固定最多 7 槽位的页码序列，始终保留首页与末页，避免翻页时控件宽度跳动。 */
export function buildPageItems(current: number, totalPages: number): PageItem[] {
  const safeTotal = Math.max(1, Math.trunc(totalPages))
  const page = Math.min(Math.max(1, Math.trunc(current)), safeTotal)
  if (safeTotal <= 7) {
    return Array.from({ length: safeTotal }, (_, index) => index + 1)
  }
  if (page <= 4) {
    return [1, 2, 3, 4, 5, 'ellipsis-end', safeTotal]
  }
  if (page >= safeTotal - 3) {
    return [
      1,
      'ellipsis-start',
      safeTotal - 4,
      safeTotal - 3,
      safeTotal - 2,
      safeTotal - 1,
      safeTotal,
    ]
  }
  return [1, 'ellipsis-start', page - 1, page, page + 1, 'ellipsis-end', safeTotal]
}

/**
 * 仅当列表首项已滚出吸顶栏上方时才回滚到面板顶部；
 * 若当前视口内已能看到首项，保持滚动位置不动，避免翻页时页面上下跳动。
 */
export function scrollPanelIfOutOfView(control: HTMLElement | null | undefined): void {
  const panel = control?.closest<HTMLElement>('.panel')
  if (!panel) return
  const topbar = control?.ownerDocument.querySelector<HTMLElement>('.topbar')
  const ceiling = topbar ? Math.max(0, topbar.getBoundingClientRect().bottom) : 0
  const firstRow = panel.querySelector<HTMLElement>('.issue-row, .run-record')
  const anchor = firstRow ?? panel
  if (anchor.getBoundingClientRect().bottom <= ceiling) {
    panel.scrollIntoView?.({ block: 'start' })
  }
}
