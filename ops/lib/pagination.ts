export const RUN_PAGE_SIZE = 24
export const CONFIG_PAGE_SIZE = 20

export function pageNumber(raw?: string) {
  if (typeof raw !== "string" || !/^[1-9]\d*$/.test(raw)) return 1
  const page = Number(raw)
  return Number.isSafeInteger(page) ? page : 1
}

// Old ?runs=N links expanded the first N records. Show the page containing the Nth.
export function historyPage(query: { page?: string; runs?: string }) {
  return query.page === undefined
    ? Math.ceil(pageNumber(query.runs) / RUN_PAGE_SIZE)
    : pageNumber(query.page)
}

export function pageBounds(requested: number, total: number, size: number) {
  const pages = Math.max(1, Math.ceil(total / size))
  const page = Math.min(requested, pages)
  return { page, pages, offset: (page - 1) * size }
}
