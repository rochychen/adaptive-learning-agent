import { ApiError } from './api'

export type ChatContext = { goal_id: string; document_id: string }
export type QuizEvent = { document_id: string; session_id: string | null; status: string }
export type Conversation = { id: string; title: string | null; document_id: string }
export type StoredTurn = { id: number; question: string; reply: string; status: 'PENDING' | 'COMPLETED' | 'INTERRUPTED' }
export type ConversationHistory = Conversation & { turns: StoredTurn[]; has_older: boolean }

export async function streamChat(
  conversationId: string,
  content: string,
  onDelta: (text: string) => void,
  signal: AbortSignal,
  context: ChatContext,
  onQuiz: (event: QuizEvent) => Promise<void>,
) {
  const response = await fetch('/v1/chat/conversations/' + conversationId + '/stream', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Accept: 'application/x-ndjson' },
    body: JSON.stringify({ content, ...context }),
    signal,
  })
  if (!response.ok) {
    const body = await response.json().catch(() => undefined)
    throw new ApiError(response.status, body?.error?.message || '发送失败')
  }
  if (!response.body || !response.headers.get('Content-Type')?.includes('application/x-ndjson')) {
    throw new Error('聊天服务没有返回流式回复')
  }

  const reader = response.body.getReader()
  const decoder = new TextDecoder()
  let pending = ''
  try {
    while (true) {
      const { value, done } = await reader.read()
      // 只有收到 done 事件才算完成，连接直接关闭意味着回复中断。
      if (done) throw new Error('连接已断开，回复尚未完成')
      pending += decoder.decode(value, { stream: true })
      const lines = pending.split('\n')
      // 一条 JSON 事件可能跨多个数据块，保留末尾未收齐的一行。
      pending = lines.pop() || ''
      for (const line of lines) {
        if (!line.trim()) continue
        const event = JSON.parse(line)
        if (event?.type === 'delta' && typeof event.text === 'string') {
          onDelta(event.text)
        } else if (event?.type === 'quiz' && typeof event.document_id === 'string'
          && (event.session_id === null || typeof event.session_id === 'string') && typeof event.status === 'string') {
          await onQuiz(event as QuizEvent)
        } else if (event?.type === 'done') {
          return
        } else if (event?.type === 'error' && typeof event.message === 'string') {
          throw new Error(event.message)
        } else {
          throw new Error('聊天流返回了无法识别的数据')
        }
      }
    }
  } finally {
    await reader.cancel().catch(() => undefined)
    reader.releaseLock()
  }
}
