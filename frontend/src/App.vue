<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { api, ApiError, post } from './api'
import { answerFor, type Question } from './questions'
import ChatPanel from './ChatPanel.vue'
import type { QuizEvent } from './chatStream'
import QuestionCard from './QuestionCard.vue'

type Goal = { goal_id: string; topic_id: string; timezone: string }
type Difficulty = 'foundation' | 'intermediate' | 'challenge'
type Adaptation = {
  mastery: number | null; evidence_count: number; next_difficulty: Difficulty
  next_focus: 'diagnostic' | 'foundation_review' | 'practice'; new_evidence: number; advanced: boolean
}
type StartResponse = { session_id: string | null; status: string }
type Session = {
  session_id: string; status: string; attempt_id: string | null; document_id: string
  source_kind?: 'topic' | 'web' | null; practice_topic?: string | null
  difficulty?: Difficulty; review_task_id?: string | null; questions: Question[]; error_message?: string | null
}
type Review = {
  id: string; document_title: string; original_stem: string | null; due_at: number; is_due: boolean
  status: 'SCHEDULED' | 'QUEUED' | 'PROCESSING' | 'READY' | 'FAILED'; error_message: string | null
}
type ReviewResult = { complete: boolean; interval_days: number | null; next_due_at: number | null }
type StudyDocument = {
  document_id: string; title: string; status: 'UPLOADED' | 'PROCESSING' | 'ANALYZED' | 'READY' | 'FAILED'
  error_message?: string | null
  generation_mode?: 'fixture' | 'rules' | 'llm' | null
  model_name?: string | null
}
type Source = { title?: string; page?: number; line?: number; url?: string; excerpt: string }
type Attempt = {
  status: string
  result: null | {
    correct_count: number; question_count: number; score?: number; adaptation?: Adaptation; review?: ReviewResult
    items: {
      question_id: string; correct: boolean; credit?: number; explanation: string; source: Source
      reference_answer?: string; answer_text?: string; points_awarded?: number; points_total?: number
    }[]
  }
}

const username = ref('learner')
const password = ref('')
const goal = ref<Goal>()
const workspaceReady = ref(false)
const session = ref<Session>()
const attempt = ref<Attempt>()
const selections = ref<Record<string, string>>({})
const busy = ref(false)
const submissionPending = ref(false)
const error = ref('')
const documents = ref<StudyDocument[]>([])
const reviews = ref<Review[]>([])
let reviewPoll: ReturnType<typeof setTimeout> | undefined
let reviewRefresh = 0
const fixtureId = 'fixture-python-basics'
const openPracticeId = 'open-topic-practice'
const selectedDocumentId = ref(fixtureId)
const selectedDocument = computed(() => documents.value.find(document => document.document_id === selectedDocumentId.value))
const roundSource = computed(() => {
  const active = session.value
  if (active?.document_id === openPracticeId) {
    return active.source_kind === 'web' ? '联网检索' : '按主题生成'
  }
  return documents.value.find(document => document.document_id === active?.document_id)?.title
})
const answeredCount = computed(() => session.value?.questions.filter(q => selections.value[q.id]?.trim()).length ?? 0)
const chatQuiz = ref<string>()
const regeneration = ref<{ documentId: string; stage: 'submitting' | 'queued' | 'complete' }>()
const selectedRegeneration = computed(() => {
  const job = regeneration.value
  return job?.documentId === selectedDocumentId.value ? job.stage : undefined
})
const startLabel = computed(() => {
  if (selectedRegeneration.value === 'complete') return '开始新一轮'
  if (!attempt.value?.result || session.value?.review_task_id || session.value?.document_id !== selectedDocumentId.value) return '开始练习'
  return attempt.value.result.adaptation ? '开始下一轮' : '再练一次'
})
let documentRefresh = 0
const difficultyLabels = { foundation: '基础', intermediate: '进阶', challenge: '挑战' }
const focusLabels = { diagnostic: '继续诊断', foundation_review: '回到基础巩固', practice: '继续练习' }
const statusLabels = { UPLOADED: '等待处理', PROCESSING: '正在处理', ANALYZED: '已解析', READY: '可练习', FAILED: '处理失败' }
let documentPoll: ReturnType<typeof setTimeout> | undefined
let poll: ReturnType<typeof setTimeout> | undefined

async function action(task: () => Promise<void>) {
  busy.value = true
  error.value = ''
  try { await task() }
  catch (failure) { error.value = failure instanceof Error ? failure.message : '请求失败' }
  finally { busy.value = false }
}

async function refreshDocuments() {
  clearTimeout(documentPoll)
  const ownerGoal = goal.value?.goal_id
  if (!ownerGoal) return
  const refreshId = ++documentRefresh
  const result = await api<StudyDocument[]>('/documents')
  if (goal.value?.goal_id !== ownerGoal || refreshId !== documentRefresh) return
  documents.value = result
  const job = regeneration.value
  if (job?.stage === 'queued') {
    const updated = result.find(document => document.document_id === job.documentId)
    if (updated?.status === 'READY') regeneration.value = { ...job, stage: 'complete' }
    if (updated?.status === 'FAILED') regeneration.value = undefined
  }
  const requested = result.find(document => document.document_id === chatQuiz.value)
  if (requested?.status === 'FAILED') chatQuiz.value = undefined
  if (requested?.status === 'READY') {
    chatQuiz.value = undefined
    await beginPractice(requested.document_id, true)
    return
  }
  if (result.some(document => document.status === 'UPLOADED' || document.status === 'PROCESSING')) {
    documentPoll = setTimeout(() => {
      refreshDocuments().catch((failure: Error) => { error.value = failure.message })
    }, 1800)
  }
}

async function uploadMaterial(file: File) {
  if (file.size > 10 * 1024 * 1024) throw new Error('文件不能超过 10 MiB')
  const form = new FormData()
  form.append('file', file)
  form.append('analyze_only', 'true')
  const document = await api<StudyDocument>('/documents', { method: 'POST', body: form })
  documents.value = [document, ...documents.value]
  selectedDocumentId.value = document.document_id
  await refreshDocuments()
}

async function openChatQuiz(next: QuizEvent) {
  if (next.document_id !== openPracticeId) selectedDocumentId.value = next.document_id
  if (next.session_id && session.value?.session_id === next.session_id) return
  if (session.value?.status === 'AWAITING_ANSWER') {
    sessionStorage.removeItem('answers:' + session.value.session_id)
    session.value = undefined
    selections.value = {}
    submissionPending.value = false
  }
  if (next.session_id && next.status === 'GENERATING') {
    session.value = {
      session_id: next.session_id, document_id: next.document_id, status: 'GENERATING',
      attempt_id: null, questions: [],
    }
    attempt.value = undefined
  }
  await acceptPractice(next, next.document_id, true)
}

const regenerate = () => action(async () => {
  const document = selectedDocument.value
  if (!document || document.document_id === fixtureId) return
  const documentId = document.document_id
  regeneration.value = { documentId, stage: 'submitting' }
  try {
    const accepted = await post<StudyDocument>('/documents/' + documentId + '/regenerate')
    // Mark the accepted job before refreshing. A fast worker can finish between requests.
    regeneration.value = { documentId, stage: 'queued' }
    documents.value = documents.value.map(item => item.document_id === documentId
      ? { ...item, status: accepted.status, error_message: null }
      : item)
    await refreshDocuments()
  } catch (failure) {
    if (regeneration.value?.stage === 'submitting') regeneration.value = undefined
    throw failure
  }
})

function dateLabel(timestamp: number) {
  return new Intl.DateTimeFormat('zh-CN', {
    timeZone: goal.value?.timezone || 'Asia/Shanghai', month: 'long', day: 'numeric',
  }).format(timestamp * 1000)
}

function preparingReview(review: Review) {
  return review.status === 'QUEUED' || review.status === 'PROCESSING'
}

function reviewButton(review: Review) {
  if (preparingReview(review)) return '正在出复习题'
  if (review.status === 'FAILED') return '重试出题'
  return review.status === 'READY' ? '进入复习' : '开始复习'
}

async function refreshReviews() {
  clearTimeout(reviewPoll)
  const owner = goal.value?.goal_id
  if (!owner) return
  const refreshId = ++reviewRefresh
  const result = await api<Review[]>('/goals/' + owner + '/reviews')
  if (goal.value?.goal_id !== owner || refreshId !== reviewRefresh) return
  reviews.value = result
  const upcoming = result.find(review => !review.is_due)
  const nextRun = result.some(preparingReview) ? 1800
    : upcoming ? Math.max(1000, upcoming.due_at * 1000 - Date.now() + 100) : null
  if (nextRun !== null) {
    reviewPoll = setTimeout(() => {
      refreshReviews().catch((failure: Error) => { error.value = failure.message })
    }, nextRun)
  }
}

const startReview = (review: Review) => action(async () => {
  const owner = goal.value?.goal_id
  if (!owner || !review.is_due || preparingReview(review)) return
  const next = await post<StartResponse>('/goals/' + owner + '/reviews/' + review.id + '/start')
  if (next.session_id) {
    await openSession(next.session_id)
  } else {
    reviews.value = reviews.value.map(item => item.id === review.id ? { ...item, status: 'QUEUED' } : item)
    await refreshReviews()
  }
})

async function loadGoal() {
  goal.value = (await api<Goal[]>('/goals'))[0]
  if (!goal.value) return
  try {
    await Promise.all([refreshDocuments(), refreshReviews()])
    const progress = await api<{ active_session_id: string | null }>('/goals/' + goal.value.goal_id + '/progress')
    const last = progress.active_session_id || sessionStorage.getItem(goal.value.goal_id)
    if (last) await openSession(last)
  } finally {
    workspaceReady.value = true
  }
}

function selectChatDocument(documentId: string) {
  selectedDocumentId.value = documents.value.some(item => item.document_id === documentId) ? documentId : fixtureId
}

async function openSession(id: string) {
  clearTimeout(poll)
  session.value = await api<Session>('/sessions/' + id)
  if (session.value.document_id !== openPracticeId) selectChatDocument(session.value.document_id)
  attempt.value = undefined
  selections.value = {}
  if (goal.value) sessionStorage.setItem(goal.value.goal_id, id)
  const saved = sessionStorage.getItem('answers:' + id)
  submissionPending.value = Boolean(saved && session.value.status === 'AWAITING_ANSWER')
  if (saved && !submissionPending.value) sessionStorage.removeItem('answers:' + id)
  if (saved && submissionPending.value) {
    const submitted = JSON.parse(saved) as { answers: { question_id: string; option_id?: string; text?: string }[] }
    selections.value = Object.fromEntries(submitted.answers.map(answer => [answer.question_id, answer.option_id ?? answer.text ?? '']))
  }
  if (session.value.status === 'GENERATING') {
    scheduleGenerationRefresh(id, 1800)
  } else {
    await refreshAttempt(id)
  }
}

function scheduleGenerationRefresh(id: string, delay: number) {
  poll = setTimeout(async () => {
    const current = session.value
    if (current?.session_id !== id || current.status !== 'GENERATING') return
    try {
      const next = await api<Session>('/sessions/' + id)
      // 请求期间可能已切换练习或刷新状态，旧响应不能覆盖当前状态。
      if (session.value !== current) return
      session.value = next
    } catch (failure) {
      if (session.value !== current) return
      if (failure instanceof ApiError && [401, 404].includes(failure.status)) {
        error.value = failure.message
        return
      }
    }
    // 仅在仍等待这轮出题时继续轮询，逐步拉长间隔。
    if (session.value?.session_id === id && session.value.status === 'GENERATING') {
      scheduleGenerationRefresh(id, Math.min(delay * 2, 10000))
    }
  }, delay)
}

async function refreshAttempt(sessionId: string, delay = 2000) {
  clearTimeout(poll)
  const attemptId = session.value?.attempt_id
  if (!attemptId) return
  const result = await api<Attempt>('/attempts/' + attemptId)
  // 评分请求返回时，用户可能已经打开另一轮练习。
  if (session.value?.session_id !== sessionId) return
  const completed = result.status === 'COMPLETED' && attempt.value?.status !== 'COMPLETED'
  attempt.value = result
  session.value.status = result.status
  if (completed) await refreshReviews()
  if (result.status === 'SCORING') {
    poll = setTimeout(() => {
      refreshAttempt(sessionId, Math.min(delay * 2, 10000)).catch((failure: Error) => {
        error.value = failure.message
      })
    }, delay)
  }
}

const login = () => action(async () => {
  await post('/auth/login', { username: username.value, password: password.value })
  password.value = ''
  await loadGoal()
})

const logout = () => action(async () => {
  await post('/auth/logout')
  clearTimeout(poll)
  clearTimeout(documentPoll)
  clearTimeout(reviewPoll)
  documentRefresh++
  reviewRefresh++
  reviews.value = []
  regeneration.value = undefined
  chatQuiz.value = undefined
  workspaceReady.value = false
  goal.value = session.value = attempt.value = undefined
  documents.value = []
  selectedDocumentId.value = fixtureId
})

async function acceptPractice(next: StartResponse, documentId: string, fromChat: boolean) {
  if (next.status === 'GENERATING' && !next.session_id) {
    if (fromChat) chatQuiz.value = documentId
    regeneration.value = { documentId, stage: 'queued' }
    documents.value = documents.value.map(item => item.document_id === documentId
      ? { ...item, status: 'UPLOADED', error_message: null }
      : item)
    await refreshDocuments()
    return
  }
  if (!next.session_id) throw new Error('未能开始练习，请稍后重试')
  await openSession(next.session_id)
  if (selectedRegeneration.value === 'complete') regeneration.value = undefined
}

async function beginPractice(documentId: string, fromChat = false) {
  if (!goal.value) return
  const next = await post<StartResponse>('/sessions', {
    goal_id: goal.value.goal_id,
    topic_id: goal.value.topic_id,
    document_id: documentId,
  })
  await acceptPractice(next, documentId, fromChat)
}

const start = () => action(async () => {
  if (selectedDocument.value?.status !== 'READY' && selectedDocument.value?.status !== 'ANALYZED') return
  await beginPractice(selectedDocumentId.value)
})

const submit = () => action(async () => {
  const round = session.value
  if (!round) return
  const storageKey = 'answers:' + round.session_id
  const pending = sessionStorage.getItem(storageKey)
  if (!pending && round.questions.some(question => !selections.value[question.id]?.trim())) {
    throw new Error('请完成每一道题后再提交')
  }
  const submission = pending ? JSON.parse(pending) : {
    key: crypto.randomUUID(),
    answers: round.questions.map(question => answerFor(question, selections.value[question.id])),
  }
  sessionStorage.setItem(storageKey, JSON.stringify(submission))
  submissionPending.value = true
  try {
    await post('/sessions/' + round.session_id + '/answers', { answers: submission.answers }, submission.key)
  } catch (failure) {
    if (failure instanceof ApiError && failure.status === 422) {
      sessionStorage.removeItem(storageKey)
      submissionPending.value = false
    }
    throw failure
  }
  sessionStorage.removeItem(storageKey)
  submissionPending.value = false
  await openSession(round.session_id)
})

const retry = () => action(async () => {
  const round = session.value
  if (!round?.attempt_id) return
  await post('/attempts/' + round.attempt_id + '/retry')
  await openSession(round.session_id)
})

const cancel = () => action(async () => {
  const round = session.value
  if (!round) return
  await post('/sessions/' + round.session_id + '/cancel')
  await openSession(round.session_id)
})

onMounted(() => loadGoal().catch((failure: Error) => {
  if (!(failure instanceof ApiError && failure.status === 401)) error.value = failure.message
}))
onUnmounted(() => { clearTimeout(poll); clearTimeout(documentPoll); clearTimeout(reviewPoll) })
</script>

<template>
  <main :class="{ 'workspace-shell': goal }">
    <header class="site-header">
      <div class="brand">
        <span class="brand-mark" aria-hidden="true"></span>
        <h1>自适应学习智能体</h1>
      </div>
      <button v-if="goal" class="quiet" :disabled="busy" @click="logout">退出</button>
    </header>
    <p role="alert" v-if="error" class="error">{{ error }}</p>
    <form v-if="!goal" class="login-form" @submit.prevent="login">
      <label>试点账号<input v-model="username" required autocomplete="username"></label>
      <label>密码<input v-model="password" required type="password" autocomplete="current-password"></label>
      <button :disabled="busy">登录</button>
    </form>
    <template v-else>
    <nav class="workspace-jump" aria-label="工作台导航">
      <a href="#chat-title">学习对话</a>
      <a href="#practice-title">练习</a>
    </nav>
    <div class="workspace">
      <ChatPanel
        v-if="workspaceReady"
        :key="goal.goal_id" :context="{ goal_id: goal.goal_id, document_id: selectedDocumentId }"
        :attachment="selectedDocument"
        :upload-material="uploadMaterial" :open-quiz="openChatQuiz" :select-document="selectChatDocument"
      />
      <section class="practice-panel" aria-labelledby="practice-title">
      <header class="panel-heading">
        <h2 id="practice-title">{{ session?.review_task_id && session.status === 'AWAITING_ANSWER' ? '错题复习' : '练习' }}</h2>
      </header>
      <form v-if="session?.status === 'AWAITING_ANSWER'" class="practice-form" @submit.prevent="submit">
        <div class="round-summary">
          <div class="round-summary-top">
            <div v-if="roundSource" class="round-source">
              <small>本轮题源</small>
              <strong>{{ roundSource }}<template v-if="session.practice_topic && session.document_id === openPracticeId"> · {{ session.practice_topic }}</template></strong>
            </div>
            <span v-if="session.difficulty && !session.review_task_id" class="difficulty">{{ difficultyLabels[session.difficulty] }}</span>
          </div>
          <div class="round-progress">
            <progress :value="answeredCount" :max="session.questions.length || 1" aria-label="作答进度"></progress>
            <span>已答 {{ answeredCount }} / {{ session.questions.length }} 题</span>
          </div>
        </div>
        <QuestionCard
          v-for="(question, index) in session.questions" :key="question.id"
          :question="question" :number="index + 1" :disabled="submissionPending"
          :model-value="selections[question.id] || ''"
          @update:model-value="selections[question.id] = $event"
        />
        <div class="actions answer-actions">
          <button :disabled="busy">{{ submissionPending ? '重发原提交' : '提交答案' }}</button>
          <button class="quiet" type="button" :disabled="busy" @click="cancel">结束本轮</button>
        </div>
      </form>
      <template v-else-if="session?.status === 'GENERATING'">
        <div class="task-status loading-quiz" aria-busy="true">
          <p role="status"><span class="quiz-spinner" aria-hidden="true"></span>正在按聊天中的要求出题…</p>
          <button type="button" class="quiet" :disabled="busy" @click="cancel">取消出题</button>
          <div class="quiz-skeleton" aria-hidden="true"><span></span><span></span><span></span></div>
        </div>
      </template>
      <template v-else-if="session?.status === 'SCORING'">
        <div class="task-status">
          <p role="status">答案已受理，等待评分。</p>
          <button class="quiet" :disabled="busy" @click="action(() => openSession(session!.session_id))">刷新状态</button>
        </div>
      </template>
      <template v-else-if="session?.status === 'SCORING_FAILED'">
        <div class="task-status task-error">
          <p role="status">本轮评分失败，已保存提交的答案。</p>
          <div class="actions">
            <button :disabled="busy" @click="retry">重试评分</button>
            <button class="quiet" :disabled="busy" @click="cancel">结束本轮</button>
          </div>
        </div>
      </template>
      <template v-else>
        <div v-if="!attempt?.result && (!session || session.status === 'CANCELLED')" class="practice-empty">
          <template v-if="chatQuiz">
            <p role="status"><span class="quiz-spinner" aria-hidden="true"></span>正在准备题目…</p>
          </template>
          <template v-else>
            <h3>还没有练习题</h3>
            <p>可以在左侧直接说想练的主题，也可以选择资料开始练习。</p>
          </template>
        </div>
        <p v-if="session?.status === 'GENERATION_FAILED'" role="status" class="error">
          {{ session.error_message || '出题失败，请重新发送出题要求' }}
        </p>
        <template v-if="attempt?.result">
          <p role="status" class="score">
            答对 {{ attempt.result.correct_count }} / {{ attempt.result.question_count }} 题
            <small v-if="attempt.result.score !== undefined">得分 {{ Math.round(attempt.result.score * 100) }}%</small>
          </p>
          <div v-if="attempt.result.adaptation" class="practice-plan">
            <strong>下一轮 · {{ difficultyLabels[attempt.result.adaptation.next_difficulty] }}</strong>
            <span> · {{ attempt.result.adaptation.advanced ? '达到升档条件' : focusLabels[attempt.result.adaptation.next_focus] }}</span>
            <small>
              本轮新增 {{ attempt.result.adaptation.new_evidence }} 条有效作答 · 累计 {{ attempt.result.adaptation.evidence_count }} 条
              <template v-if="attempt.result.adaptation.mastery !== null">
                · 掌握度 {{ Math.round(attempt.result.adaptation.mastery * 100) }}%
              </template>
            </small>
          </div>
          <p v-if="attempt.result.review" class="practice-plan" role="status">
            <template v-if="attempt.result.review.complete">这道错题的复习已完成。</template>
            <template v-else-if="attempt.result.review.next_due_at">
              下次复习 · {{ dateLabel(attempt.result.review.next_due_at) }}（{{ attempt.result.review.interval_days }} 天后）
            </template>
          </p>
          <ol class="result-list">
            <li v-for="item in attempt.result.items" :key="item.question_id">
              <strong class="result-mark" :class="{ correct: item.correct, partial: !item.correct && item.credit }">{{ item.correct ? '答对' : item.credit ? '部分正确' : '答错' }}</strong>
              <span v-if="item.points_total !== undefined"> · 命中 {{ item.points_awarded }} / {{ item.points_total }} 个要点</span>
              <small v-if="item.answer_text">你的答案 · {{ item.answer_text }}</small>
              <small v-if="item.reference_answer">参考答案 · {{ item.reference_answer }}</small>
              <p class="answer-explanation">{{ item.explanation }}</p>
              <aside class="result-source">
                <small v-if="item.source.url">
                  <a :href="item.source.url" target="_blank" rel="noopener noreferrer">{{ item.source.title || '网页来源' }}</a>
                </small>
                <small v-else>
                  {{ item.source.title || 'Python 基础固定资料' }}
                  <template v-if="item.source.page"> · 第 {{ item.source.page }} 页</template>
                  <template v-else-if="item.source.line"> · 第 {{ item.source.line }} 行</template>
                </small>
                <p v-if="item.source.excerpt">{{ item.source.excerpt }}</p>
              </aside>
            </li>
          </ol>
        </template>
        <section v-if="reviews.length" class="reviews" aria-label="错题复习">
          <h3>错题复习</h3>
          <ul>
            <li v-for="review in reviews" :key="review.id">
              <div>
                <strong>{{ review.original_stem || review.document_title }}</strong>
                <small>{{ review.document_title }} · {{ review.is_due ? '已到期' : dateLabel(review.due_at) + '复习' }}</small>
                <small v-if="review.error_message" role="status" class="error">{{ review.error_message }}</small>
              </div>
              <button
                v-if="review.is_due" type="button" class="quiet"
                :disabled="busy || preparingReview(review)" @click="startReview(review)"
              >{{ reviewButton(review) }}</button>
            </li>
          </ul>
        </section>
        <section class="sources" aria-label="选择练习资料">
          <label class="document-choice">本轮资料
            <select v-model="selectedDocumentId">
              <option v-for="document in documents" :key="document.document_id" :value="document.document_id">
                {{ document.title }} · {{ statusLabels[document.status] }}
              </option>
            </select>
          </label>
          <p v-if="selectedRegeneration === 'submitting'" role="status">正在提交重新出题请求…</p>
          <p v-else-if="selectedDocument?.error_message" role="status" class="error">{{ selectedDocument.error_message }}</p>
          <p v-else-if="selectedDocument && selectedDocument.status !== 'READY' && selectedDocument.status !== 'ANALYZED'" role="status">
            {{ statusLabels[selectedDocument.status] }}，{{ chatQuiz === selectedDocument.document_id ? '题目准备好后会在这里打开。' : '完成后可开始练习。' }}
          </p>
          <p v-else-if="selectedRegeneration === 'complete' && selectedDocument?.status === 'READY'" role="status" class="success">
            出题完成。点「开始新一轮」进入练习。
          </p>
          <p v-if="selectedDocument?.status === 'READY' && selectedDocument.generation_mode === 'llm'" class="source-mode">
            大模型出题 · {{ selectedDocument.model_name }}
          </p>
          <p v-else-if="selectedDocument?.status === 'READY' && selectedDocument.generation_mode === 'rules'" class="source-mode">
            本地规则出题 · 基础难度
          </p>
          <div class="actions">
            <button :disabled="busy || !!chatQuiz || (selectedDocument?.status !== 'READY' && selectedDocument?.status !== 'ANALYZED')" @click="start">
              {{ startLabel }}
            </button>
            <button
              v-if="selectedDocument && selectedDocument.document_id !== fixtureId
                && (selectedDocument.status === 'READY' || selectedDocument.status === 'FAILED')"
              class="quiet" :disabled="busy" @click="regenerate"
            >重新出题</button>
          </div>
        </section>
      </template>
      </section>
    </div>
    </template>
  </main>
</template>

<style>
:root {
  font-family: 'Microsoft YaHei', system-ui, sans-serif;
  color: #192e2a;
  background: #eef2ef;
  --ink: #192e2a;
  --muted: #53675f;
  --accent: #14604f;
  --accent-dark: #104c3f;
  --line: #dbe4de;
  --field-line: #9cab9f;
  --soft: #f3f7f4;
  --tint: #e4f2eb;
  --danger: #972f31;
}
body { margin: 0; background: linear-gradient(145deg, #e2eee6, #f5f5ef 62%, #edf2ef) fixed; }
*, *::before, *::after { box-sizing: border-box; }
main { max-width: 460px; margin: 9vh auto; padding: clamp(24px, 5vw, 40px); background: #fff; border: 1px solid var(--line); border-radius: 24px; box-shadow: 0 14px 38px #243e3020; }
main.workspace-shell { max-width: 1380px; margin: 0 auto; padding: 24px clamp(16px, 3vw, 38px) 36px; background: transparent; border: 0; box-shadow: none; }
.site-header { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 22px; }
.brand { display: flex; align-items: center; gap: 12px; min-width: 0; }
.brand-mark { width: 42px; height: 42px; flex: 0 0 42px; position: relative; background: var(--accent); border-radius: 13px; }
.brand-mark::before, .brand-mark::after { content: ''; position: absolute; top: 12px; width: 10px; height: 17px; border: 1.6px solid #eff9f1; border-radius: 2px; }
.brand-mark::before { left: 10px; transform: skewY(12deg); }
.brand-mark::after { right: 10px; transform: skewY(-12deg); }
h1 { font-size: clamp(20px, 3.3vw, 28px); margin: 0; line-height: 1.3; }
h2 { margin: 0; font-size: 19px; line-height: 1.4; }
h3 { margin: 0; font-size: 16px; }
.workspace-jump { display: none; }
.workspace { display: grid; grid-template-columns: minmax(318px, 2fr) minmax(0, 3fr); align-items: start; gap: clamp(16px, 2vw, 26px); }
.workspace > section { background: #fff; border: 1px solid var(--line); border-radius: 20px; box-shadow: 0 8px 24px #243e300b; }
.workspace > .chat-panel { position: sticky; top: 16px; height: clamp(540px, calc(100dvh - 112px), 900px); }
.practice-panel { min-width: 0; padding: clamp(17px, 2.7vw, 28px); }
.panel-heading { padding-bottom: 16px; border-bottom: 1px solid var(--line); margin-bottom: 18px; }
.login-form { display: grid; gap: 15px; }
.login-form label, .document-choice { display: grid; gap: 6px; font-weight: 600; color: var(--ink); }
.login-form input, select { width: 100%; min-width: 0; padding: 9px 11px; min-height: 42px; border: 1px solid var(--field-line); border-radius: 9px; background: white; color: var(--ink); font: inherit; }
button { background: var(--accent); border: 1px solid var(--accent); color: white; border-radius: 9px; min-height: 42px; padding: 8px 14px; font: inherit; font-weight: 600; cursor: pointer; }
button:not(:disabled):hover { background: var(--accent-dark); }
button:disabled { opacity: .5; cursor: default; }
button.quiet { background: #fff; color: var(--accent-dark); border-color: var(--line); }
button.quiet:not(:disabled):hover { background: var(--soft); border-color: var(--field-line); }
:where(a, button, input, select, textarea):focus-visible { outline: 2px solid var(--accent); outline-offset: 3px; }
.actions { display: flex; flex-wrap: wrap; gap: 8px; }
.round-summary, .task-status, .sources { background: var(--soft); border: 1px solid var(--line); border-radius: 13px; padding: 14px; }
.round-summary { margin-bottom: 21px; }
.round-summary-top, .round-progress { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.round-source { min-width: 0; overflow-wrap: anywhere; }
.round-source small { margin: 0 0 4px; }
.difficulty, .result-mark { border-radius: 100px; background: var(--tint); color: var(--accent-dark); padding: 4px 9px; font-size: .82rem; white-space: nowrap; }
.round-progress { margin-top: 10px; color: var(--muted); font-size: .87rem; }
.round-progress progress { flex: 1; min-width: 0; height: 8px; border: 0; border-radius: 10px; accent-color: var(--accent); overflow: hidden; }
.round-progress progress::-webkit-progress-bar { background: #d9e6de; }
.round-progress progress::-webkit-progress-value { background: var(--accent); }
.answer-actions { justify-content: space-between; padding-top: 5px; }
.task-status { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px; }
.task-status p { margin: 0; }
.loading-quiz p, .practice-empty p[role=status] { display: flex; align-items: center; justify-content: center; gap: 10px; }
.quiz-spinner { display: inline-block; width: 17px; height: 17px; flex: 0 0 17px; border: 2px solid var(--line); border-top-color: var(--accent); border-radius: 50%; animation: quiz-spin .85s linear infinite; }
.quiz-skeleton { display: grid; gap: 8px; width: 100%; padding-top: 5px; }
.quiz-skeleton span { height: 13px; border-radius: 6px; background: var(--line); animation: quiz-pulse 1.35s ease-in-out infinite alternate; }
.quiz-skeleton span:nth-child(2) { width: 76%; }
.quiz-skeleton span:nth-child(3) { width: 58%; }
.practice-empty { padding: 26px 14px; text-align: center; background: var(--soft); border: 1px dashed var(--field-line); border-radius: 13px; color: var(--muted); }
.practice-empty h3 { color: var(--ink); }
.practice-empty p { margin: 8px 0 0; line-height: 1.6; }
@keyframes quiz-spin { to { transform: rotate(360deg); } }
@keyframes quiz-pulse { to { opacity: .45; } }
@media (prefers-reduced-motion: reduce) { .quiz-spinner, .quiz-skeleton span { animation: none; } }
.task-error { background: #fff6f4; border-color: #edceca; }
.sources { margin-top: 18px; }
.panel-heading + .sources { margin-top: 0; }
.sources .actions { margin-top: 14px; }
.sources p { margin: 8px 0 0; }
.score { display: flex; flex-wrap: wrap; align-items: baseline; gap: 10px; padding: 15px; margin: 0 0 12px; border-radius: 13px; background: var(--tint); color: var(--accent-dark); font-size: 22px; font-weight: 700; }
.score small { font-size: .9rem; }
.result-list { padding-left: 24px; }
.result-list li { padding: 12px; border: 1px solid var(--line); border-radius: 11px; margin-bottom: 10px; }
.result-list li::marker { color: var(--muted); font-weight: 600; }
.result-mark { background: #fae9e6; color: var(--danger); display: inline-block; }
.result-mark.correct { background: var(--tint); color: var(--accent-dark); }
.result-mark.partial { background: #f9eed3; color: #694c15; }
.answer-explanation { margin: 9px 0; white-space: pre-wrap; overflow-wrap: anywhere; line-height: 1.6; }
.result-source { background: var(--soft); padding: 8px 10px; border-radius: 8px; overflow-wrap: anywhere; }
.result-source small { margin: 0; }
.result-source p { margin: 4px 0 0; font-size: .88rem; line-height: 1.55; }
.reviews { margin: 16px 0; }
.reviews ul { list-style: none; padding: 0; margin: 9px 0 0; }
.reviews li { display: flex; justify-content: space-between; align-items: start; gap: 12px; padding: 11px 0; border-top: 1px solid var(--line); overflow-wrap: anywhere; }
.reviews button { flex: 0 0 auto; }
.practice-plan { padding: 12px; background: var(--soft); border-left: 3px solid var(--accent); border-radius: 7px; }
small { display: block; color: var(--muted); margin-top: 4px; }
.source-mode { font-size: .87rem; color: var(--muted); }
.success { color: var(--accent-dark); font-weight: 650; }
.error { color: var(--danger); }
@media (max-width: 820px) {
  main { margin: 24px auto; width: calc(100% - 28px); }
  main.workspace-shell { width: 100%; margin: 0; padding: 14px 12px 24px; }
  .site-header { margin-bottom: 14px; }
  .brand-mark { width: 36px; height: 36px; flex-basis: 36px; }
  .brand-mark::before, .brand-mark::after { top: 9px; }
  .brand-mark::before { left: 7px; }
  .brand-mark::after { right: 7px; }
  .workspace-jump { display: flex; gap: 4px; position: sticky; top: 6px; z-index: 2; margin-bottom: 12px; padding: 4px; border: 1px solid var(--line); border-radius: 11px; background: #fff; box-shadow: 0 3px 10px #243e3018; }
  .workspace-jump a { flex: 1; padding: 9px 6px; color: var(--accent-dark); text-align: center; text-decoration: none; font-weight: 600; border-radius: 8px; }
  .workspace-jump a:hover { background: var(--tint); }
  .workspace { grid-template-columns: minmax(0, 1fr); gap: 14px; }
  .workspace > .chat-panel { position: static; height: clamp(500px, 76dvh, 650px); }
  #chat-title, #practice-title { scroll-margin-top: 72px; }
}
</style>
