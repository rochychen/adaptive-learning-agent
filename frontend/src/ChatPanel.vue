<script setup lang="ts">
import { nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import { api, post } from './api'
import { streamChat, type ChatContext, type Conversation, type ConversationHistory, type QuizEvent, type StoredTurn } from './chatStream'

const props = defineProps<{
  context: ChatContext
  attachment?: { title: string; status: string; error_message?: string | null }
  uploadMaterial: (file: File) => Promise<void>
  openQuiz: (event: QuizEvent) => Promise<void>
  selectDocument: (id: string) => void
}>()
const fileInput = ref<HTMLInputElement | null>(null)
const uploading = ref(false)
const uploadError = ref('')
const fileLabel: Record<string, string> = {
  UPLOADED: '等待处理', PROCESSING: '正在处理', ANALYZED: '已解析，可提问或出题',
  READY: '资料可用', FAILED: '处理失败',
}
const quickPrompts = ['总结这份资料的核心内容', '帮我出题', '列出最容易混淆的知识点']

async function attach(event: Event) {
  const input = event.currentTarget as HTMLInputElement
  const file = input.files?.[0]
  if (!file) return
  input.value = ''
  uploading.value = true
  uploadError.value = ''
  try {
    await props.uploadMaterial(file)
  } catch (failure) {
    uploadError.value = failure instanceof Error ? failure.message : '上传失败，请重试'
  } finally {
    uploading.value = false
  }
}

const conversations = ref<Conversation[]>([])
const activeId = ref('')
const turns = ref<StoredTurn[]>([])
const hasOlder = ref(false)
const loading = ref(true)
const draft = ref('')
const pendingText = ref('')
const partialReply = ref('')
const notice = ref('')
let controller: AbortController | undefined
let scrollFrame: number | undefined
let historyPoll: ReturnType<typeof setTimeout> | undefined
let disposed = false
const pending = ref(false)
const error = ref('')
const timeline = ref<HTMLElement | null>(null)
const selectedKey = 'learning-chat:' + props.context.goal_id
const conversationsPath = '/chat/conversations'

function scrollToReply() {
  if (scrollFrame !== undefined) return
  scrollFrame = requestAnimationFrame(async () => {
    scrollFrame = undefined
    await nextTick()
    if (timeline.value) timeline.value.scrollTop = timeline.value.scrollHeight
  })
}

function selectConversation(conversation: ConversationHistory) {
  clearTimeout(historyPoll)
  activeId.value = conversation.id
  turns.value = conversation.turns
  hasOlder.value = conversation.has_older
  localStorage.setItem(selectedKey, conversation.id)
  props.selectDocument(conversation.document_id)
  notice.value = ''
  if (turns.value.some(turn => turn.status === 'PENDING')) pollHistory(conversation.id)
  scrollToReply()
}

async function updateHistory(id: string, retainedReply = '') {
  const history = await api<ConversationHistory>(conversationsPath + '/' + id)
  if (disposed || activeId.value !== id) return
  const oldest = history.turns[0]?.id
  const earlier = oldest === undefined ? [] : turns.value.filter(turn => turn.id < oldest)
  const latest = history.turns.at(-1)
  // 服务器尚未返回保存的回复时，保留用户已经看到的流式内容。
  if (latest?.status === 'PENDING' && retainedReply && !latest.reply) latest.reply = retainedReply
  turns.value = [...earlier, ...history.turns]
  if (!earlier.length) hasOlder.value = history.has_older
  const { id: conversationId, title, document_id } = history
  conversations.value = [{ id: conversationId, title, document_id }, ...conversations.value.filter(item => item.id !== id)]
  if (latest?.status === 'PENDING') pollHistory(id, latest.reply)
  scrollToReply()
}

function pollHistory(id: string, retainedReply = '') {
  clearTimeout(historyPoll)
  historyPoll = setTimeout(() => {
    updateHistory(id, retainedReply).catch(failure => {
      if (!disposed && activeId.value === id) error.value = failure.message
    })
  }, 2000)
}

async function conversationAction(task: () => Promise<void>) {
  loading.value = true
  error.value = ''
  try {
    await task()
  } catch (failure) {
    if (!disposed) error.value = failure instanceof Error ? failure.message : '无法读取聊天记录'
  } finally {
    loading.value = false
  }
}

async function createConversation(documentId: string) {
  const conversation = await post<Conversation>(conversationsPath, { document_id: documentId })
  if (!disposed) {
    conversations.value = [conversation, ...conversations.value]
    selectConversation({ ...conversation, turns: [], has_older: false })
  }
  return conversation.id
}

function newConversation() {
  return conversationAction(async () => {
    await createConversation(props.context.document_id)
    draft.value = ''
  })
}

function deleteConversation() {
  const current = conversations.value.find(item => item.id === activeId.value)
  if (!current || !window.confirm('删除「' + (current.title || '新对话') + '」及其中的全部消息？此操作无法撤销。')) return
  return conversationAction(async () => {
    await api(conversationsPath + '/' + current.id, { method: 'DELETE' })
    if (disposed) return
    clearTimeout(historyPoll)
    conversations.value = conversations.value.filter(item => item.id !== current.id)
    activeId.value = ''
    turns.value = []
    hasOlder.value = false
    draft.value = ''
    localStorage.removeItem(selectedKey)
    notice.value = '会话已删除'
    const next = conversations.value[0]
    if (next) {
      const history = await api<ConversationHistory>(conversationsPath + '/' + next.id)
      if (!disposed) {
        selectConversation(history)
        notice.value = '会话已删除'
      }
    }
  })
}

async function switchConversation(event: Event) {
  const select = event.target as HTMLSelectElement
  const id = select.value
  if (id === activeId.value) return
  await conversationAction(async () => {
    const history = await api<ConversationHistory>(conversationsPath + '/' + id)
    if (disposed) return
    selectConversation(history)
    draft.value = ''
  })
  select.value = activeId.value
}

function loadEarlier() {
  return conversationAction(async () => {
    const first = turns.value[0]
    if (!first) return
    const history = await api<ConversationHistory>(conversationsPath + '/' + activeId.value + '?before=' + first.id)
    if (disposed) return
    const oldHeight = timeline.value?.scrollHeight ?? 0
    turns.value = [...history.turns, ...turns.value]
    hasOlder.value = history.has_older
    await nextTick()
    // 在顶部插入更早的消息后，保持原先正在阅读的内容在同一位置。
    if (timeline.value) timeline.value.scrollTop += timeline.value.scrollHeight - oldHeight
  })
}

async function send() {
  const content = draft.value.trim()
  if (!content || pending.value || loading.value) return
  const context = { ...props.context }
  const request = new AbortController()
  let id = activeId.value
  controller = request
  clearTimeout(historyPoll)
  pending.value = true
  pendingText.value = content
  partialReply.value = ''
  error.value = ''
  notice.value = ''
  scrollToReply()
  try {
    if (!id) id = await createConversation(context.document_id)
    if (request.signal.aborted) return
    await streamChat(id, content, text => {
      partialReply.value += text
      scrollToReply()
    }, request.signal, context, props.openQuiz)
    if (!partialReply.value.trim()) throw new Error('模型没有返回可显示的回复')
    draft.value = ''
  } catch (failure) {
    if (partialReply.value.trim()) draft.value = ''
    if (request.signal.aborted) {
      notice.value = '已停止这次回复'
    } else {
      error.value = failure instanceof Error ? failure.message : '发送失败'
    }
  } finally {
    if (!disposed && id) {
      try {
        await updateHistory(id, partialReply.value)
      } catch (failure) {
        if (!error.value) error.value = failure instanceof Error ? failure.message : '无法刷新聊天记录'
      }
    }
    controller = undefined
    pending.value = false
    pendingText.value = ''
    partialReply.value = ''
    scrollToReply()
  }
}

function stop() {
  controller?.abort()
}

function applyPrompt(text: string) {
  draft.value = text
}

onMounted(() => conversationAction(async () => {
  const list = await api<Conversation[]>(conversationsPath)
  if (disposed) return
  conversations.value = list
  const stored = localStorage.getItem(selectedKey)
  const current = list.find(conversation => conversation.id === stored) ?? list[0]
  if (!current) return
  const history = await api<ConversationHistory>(conversationsPath + '/' + current.id)
  if (!disposed) selectConversation(history)
}))

onBeforeUnmount(() => {
  disposed = true
  controller?.abort()
  clearTimeout(historyPoll)
  if (scrollFrame !== undefined) cancelAnimationFrame(scrollFrame)
})
</script>

<template>
  <section class="chat-panel" aria-labelledby="chat-title">
    <header class="chat-header">
      <div class="chat-title-row">
        <h2 id="chat-title">学习对话</h2>
        <div class="chat-header-actions">
          <button type="button" class="quiet compact-btn" :disabled="loading || pending || uploading" @click="newConversation">
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
              <path d="M12 5v14M5 12h14" stroke-linecap="round"/>
            </svg>
            新建
          </button>
          <button
            v-if="activeId" type="button" class="ghost compact-btn delete-chat" aria-label="删除当前会话"
            :disabled="loading || pending || uploading" @click="deleteConversation"
          >
            删除
          </button>
        </div>
      </div>
      <div class="conversation-bar">
        <label for="chat-conversation" class="sr-only">聊天会话</label>
        <select id="chat-conversation" :value="activeId" :disabled="loading || pending || uploading" @change="switchConversation">
          <option v-if="!conversations.length" value="">暂无历史会话</option>
          <option v-for="conversation in conversations" :key="conversation.id" :value="conversation.id">
            {{ conversation.title || '新对话' }}
          </option>
        </select>
      </div>
      <div v-if="attachment" class="attachment" role="status">
        <svg class="attachment-icon" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
          <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/>
          <polyline points="14 2 14 8 20 8"/>
        </svg>
        <div class="attachment-info">
          <strong :title="attachment.title">{{ attachment.title }}</strong>
          <span class="attachment-status" :class="{ failed: attachment.status === 'FAILED', processing: attachment.status === 'UPLOADED' || attachment.status === 'PROCESSING' }">
            <i class="status-dot" aria-hidden="true"></i>
            {{ attachment.error_message || fileLabel[attachment.status] }}
          </span>
        </div>
      </div>
    </header>

    <div ref="timeline" class="chat-timeline" role="log" aria-live="polite">
      <button v-if="hasOlder" type="button" class="quiet load-earlier" :disabled="loading || pending" @click="loadEarlier">
        加载更早消息
      </button>

      <div v-if="!turns.length && !pending" class="chat-empty">
        <div class="empty-badge" aria-hidden="true">
          <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8">
            <path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/>
          </svg>
        </div>
        <p class="empty-title">{{ loading ? '正在读取聊天记录…' : '围绕当前资料开始对话' }}</p>
        <p v-if="!loading" class="empty-desc">上传文本、Markdown 或 PDF 资料后，可随时提问细节、梳理重点或直接生成练习题。</p>
        <div v-if="!loading" class="prompt-chips">
          <button v-for="prompt in quickPrompts" :key="prompt" type="button" class="prompt-chip" @click="applyPrompt(prompt)">
            {{ prompt }}
          </button>
        </div>
      </div>

      <template v-for="turn in turns" :key="turn.id">
        <div class="chat-turn user">
          <span class="turn-role">你</span>
          <p class="turn-bubble">{{ turn.question }}</p>
        </div>
        <div class="chat-turn assistant">
          <span class="turn-role">
            {{ turn.status === 'COMPLETED' ? '学习助手' : turn.status === 'PENDING' ? '学习助手 · 正在回复' : '学习助手 · 回复已中断' }}
          </span>
          <p v-if="turn.reply" class="turn-bubble">{{ turn.reply }}</p>
        </div>
      </template>

      <template v-if="pending">
        <div class="chat-turn user">
          <span class="turn-role">你</span>
          <p class="turn-bubble">{{ pendingText }}</p>
        </div>
        <div v-if="partialReply" class="chat-turn assistant" aria-live="off">
          <span class="turn-role">学习助手 · 正在回复</span>
          <p class="turn-bubble">{{ partialReply }}</p>
        </div>
        <div v-else class="chat-turn assistant" role="status">
          <span class="turn-role">学习助手</span>
          <div class="turn-bubble thinking">
            <span class="typing-dots" aria-hidden="true"><i></i><i></i><i></i></span>
            <span>正在思考…</span>
          </div>
        </div>
      </template>
    </div>

    <div v-if="error || notice || uploadError" class="chat-alerts">
      <p v-if="error" role="alert" class="alert-banner error">{{ error }}</p>
      <p v-else-if="notice" role="status" class="chat-notice">{{ notice }}</p>
      <p v-if="uploadError" role="alert" class="alert-banner error">{{ uploadError }}</p>
    </div>

    <form class="chat-composer" @submit.prevent="send">
      <label for="chat-message" class="sr-only">消息</label>
      <div class="composer-box">
        <textarea
          id="chat-message" v-model="draft" rows="2" maxlength="3000" :disabled="pending || loading"
          placeholder="问资料内容，或输入「帮我出题」… (Enter 发送)" @keydown.enter.exact.prevent="send"
        />
        <div class="composer-actions">
          <input ref="fileInput" type="file" accept=".txt,.md,.pdf" hidden @change="attach">
          <button type="button" class="ghost compact-btn upload-btn" :disabled="uploading || pending || loading" @click="fileInput?.click()">
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
              <path d="M21.44 11.05l-9.19 9.19a6 6 0 0 1-8.49-8.49l9.19-9.19a4 4 0 0 1 5.66 5.66l-9.2 9.19a2 2 0 0 1-2.83-2.83l8.49-8.48"/>
            </svg>
            {{ uploading ? '上传中…' : '上传资料' }}
          </button>
          <button v-if="pending" class="quiet compact-btn" type="button" @click="stop">
            <svg width="13" height="13" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
              <rect x="6" y="6" width="12" height="12" rx="2"/>
            </svg>
            停止
          </button>
          <button v-else class="send-btn compact-btn" :disabled="loading || !draft.trim()">
            发送
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" aria-hidden="true">
              <line x1="22" y1="2" x2="11" y2="13"/>
              <polygon points="22 2 15 22 11 13 2 9 22 2"/>
            </svg>
          </button>
        </div>
      </div>
    </form>
  </section>
</template>

<style scoped>
.chat-panel {
  display: flex;
  flex-direction: column;
  min-width: 0;
  overflow: hidden;
}

.chat-header {
  display: grid;
  gap: 10px;
  padding: 18px 20px 14px;
  border-bottom: 1px solid var(--line);
  background: var(--surface);
}

.chat-title-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}

.chat-title-row h2 {
  font-size: 1.05rem;
  font-weight: 700;
  letter-spacing: -0.01em;
}

.chat-header-actions {
  display: flex;
  align-items: center;
  gap: 6px;
}

.compact-btn {
  min-height: 32px;
  padding: 0 10px;
  font-size: 0.8rem;
  border-radius: 8px;
}

.delete-chat:not(:disabled):hover {
  color: var(--danger);
  background: var(--danger-soft);
}

.conversation-bar select {
  min-height: 36px;
  font-size: 0.86rem;
  background: var(--surface-muted);
  border-color: var(--line);
}

.attachment {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 8px 12px;
  background: var(--surface-muted);
  border: 1px solid var(--line);
  border-radius: 10px;
  min-width: 0;
}

.attachment-icon {
  color: var(--accent);
  flex-shrink: 0;
}

.attachment-info {
  min-width: 0;
  flex: 1;
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}

.attachment-info strong {
  font-size: 0.83rem;
  font-weight: 600;
  color: var(--ink);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  max-width: 100%;
}

.attachment-status {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 0.75rem;
  color: var(--accent-hover);
  white-space: nowrap;
}

.status-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--accent);
}

.attachment-status.processing {
  color: var(--warning);
}

.attachment-status.processing .status-dot {
  background: var(--warning);
}

.attachment-status.failed {
  color: var(--danger);
}

.attachment-status.failed .status-dot {
  background: var(--danger);
}

.chat-timeline {
  min-height: 0;
  flex: 1;
  overflow-y: auto;
  overscroll-behavior: contain;
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 16px;
  padding: 18px 20px;
  scrollbar-width: thin;
}

.load-earlier {
  align-self: center;
  min-height: 30px;
  padding: 0 12px;
  font-size: 0.78rem;
  border-radius: 999px;
}

.chat-empty {
  margin: auto 0;
  width: 100%;
  padding: 24px 18px;
  text-align: center;
  background: var(--surface-muted);
  border: 1px dashed var(--line-strong);
  border-radius: var(--radius-md);
}

.empty-badge {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 40px;
  height: 40px;
  margin-bottom: 10px;
  border-radius: 12px;
  background: var(--accent-soft);
  color: var(--accent);
}

.empty-title {
  font-size: 0.94rem;
  font-weight: 600;
  color: var(--ink);
}

.empty-desc {
  margin-top: 6px;
  font-size: 0.82rem;
  line-height: 1.55;
  color: var(--muted);
}

.prompt-chips {
  display: flex;
  flex-wrap: wrap;
  justify-content: center;
  gap: 6px;
  margin-top: 14px;
}

.prompt-chip {
  min-height: 30px;
  padding: 0 11px;
  border-radius: 999px;
  border: 1px solid var(--line-strong);
  background: var(--surface);
  color: var(--ink-secondary);
  font-size: 0.78rem;
  font-weight: 500;
}

.prompt-chip:not(:disabled):hover {
  background: var(--accent-soft);
  border-color: var(--accent-border);
  color: var(--accent-hover);
}

.chat-turn {
  max-width: 88%;
  flex-shrink: 0;
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.chat-turn.user {
  align-self: flex-end;
  align-items: flex-end;
}

.turn-role {
  padding: 0 4px;
  font-size: 0.74rem;
  font-weight: 500;
  color: var(--muted);
}

.turn-bubble {
  padding: 10px 14px;
  background: var(--surface-muted);
  border: 1px solid var(--line);
  border-radius: 14px 14px 14px 4px;
  font-size: 0.9rem;
  line-height: 1.65;
  color: var(--ink);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.chat-turn.user .turn-bubble {
  background: var(--accent-soft);
  border-color: var(--accent-border);
  border-radius: 14px 14px 4px 14px;
}

.turn-bubble.thinking {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  color: var(--muted);
  font-size: 0.84rem;
}

.chat-alerts {
  padding: 0 20px 8px;
  display: grid;
  gap: 6px;
}

.chat-notice {
  font-size: 0.8rem;
  color: var(--muted);
  padding: 4px 2px;
}

.chat-composer {
  padding: 12px 20px 18px;
  border-top: 1px solid var(--line);
  background: var(--surface);
}

.composer-box {
  display: grid;
  gap: 8px;
  padding: 10px 12px 8px;
  border: 1px solid var(--line-strong);
  border-radius: 14px;
  background: var(--surface);
  transition: border-color 0.16s ease, box-shadow 0.16s ease;
}

.composer-box:focus-within {
  border-color: var(--accent);
  box-shadow: 0 0 0 3px rgba(13, 122, 95, 0.12);
}

.composer-box textarea {
  border: 0;
  padding: 0;
  background: transparent;
  font-size: 0.9rem;
  line-height: 1.55;
  resize: none;
  max-height: 120px;
  box-shadow: none;
}

.composer-box textarea:focus-visible {
  outline: none;
  box-shadow: none;
}

.composer-actions {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.upload-btn {
  color: var(--ink-secondary);
}

.send-btn {
  padding: 0 14px;
}
</style>
