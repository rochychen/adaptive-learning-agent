export class ApiError extends Error {
  constructor(readonly status: number, message: string) { super(message) }
}

export async function api<T>(url: string, options?: RequestInit): Promise<T> {
  const response = await fetch('/v1' + url, options)
  if (response.status === 204) return undefined as T
  const body = await response.json()
  if (!response.ok) throw new ApiError(response.status, body.error?.message || '请求失败')
  return body.data as T
}

export function post<T>(url: string, data?: object, key?: string) {
  const headers: Record<string, string> = {}
  if (data) headers['Content-Type'] = 'application/json'
  if (key) headers['Idempotency-Key'] = key
  return api<T>(url, { method: 'POST', headers, body: data && JSON.stringify(data) })
}
