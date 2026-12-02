<script setup lang="ts">
import { usesOptions, type Question } from './questions'

defineProps<{ question: Question; number: number; disabled: boolean; modelValue: string }>()
const emit = defineEmits<{ 'update:modelValue': [value: string] }>()
const labels = { single_choice: '单选题', true_false: '判断题', fill_blank: '填空题', short_answer: '简答题' }
</script>

<template>
  <fieldset class="question-card" :disabled="disabled">
    <legend class="sr-only">{{ number }}. {{ labels[question.type] }}</legend>
    <div class="question-meta">
      <span class="question-number">Q{{ number }}</span>
      <span class="question-type">{{ labels[question.type] }}</span>
    </div>
    <p class="question-stem">{{ question.stem }}</p>
    <div v-if="usesOptions(question)" class="question-options" :class="{ binary: question.type === 'true_false' }">
      <label v-for="option in question.options" :key="option.id" class="question-option">
        <input
          type="radio" :name="question.id" :value="option.id" :checked="modelValue === option.id"
          required @change="emit('update:modelValue', option.id)"
        >
        <span class="option-text">{{ option.text }}</span>
      </label>
    </div>
    <input
      v-else-if="question.type === 'fill_blank'" class="written-answer" type="text"
      :aria-label="'第 ' + number + ' 题填空答案'" placeholder="输入填空答案…"
      :value="modelValue" maxlength="1200" required
      @input="emit('update:modelValue', ($event.target as HTMLInputElement).value)"
    >
    <textarea
      v-else class="written-answer" rows="4" :aria-label="'第 ' + number + ' 题简答答案'"
      placeholder="写出答案要点…" :value="modelValue" maxlength="1200" required
      @input="emit('update:modelValue', ($event.target as HTMLTextAreaElement).value)"
    />
  </fieldset>
</template>

<style scoped>
.question-card {
  min-width: 0;
  margin: 0 0 16px;
  padding: 18px 20px;
  background: var(--surface);
  border: 1px solid var(--line);
  border-radius: var(--radius-md);
  box-shadow: var(--shadow-sm);
  transition: border-color 0.16s ease, box-shadow 0.16s ease;
}

.question-card:focus-within {
  border-color: var(--accent-border);
  box-shadow: 0 4px 16px -4px rgba(13, 122, 95, 0.08);
}

.question-meta {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 10px;
}

.question-number {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 26px;
  height: 22px;
  padding: 0 7px;
  border-radius: 6px;
  background: var(--accent-soft);
  color: var(--accent-hover);
  font-size: 0.75rem;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
}

.question-type {
  font-size: 0.75rem;
  font-weight: 600;
  color: var(--muted);
}

.question-stem {
  margin: 0 0 14px;
  font-size: 0.96rem;
  line-height: 1.65;
  font-weight: 600;
  color: var(--ink);
  overflow-wrap: anywhere;
}

.question-options {
  display: grid;
  gap: 8px;
}

.question-options.binary {
  grid-template-columns: repeat(2, minmax(0, 1fr));
}

.question-option {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  margin: 0;
  min-height: 42px;
  padding: 10px 13px;
  border: 1px solid var(--line-strong);
  border-radius: 10px;
  background: var(--surface);
  cursor: pointer;
  overflow-wrap: anywhere;
  transition: background-color 0.14s ease, border-color 0.14s ease;
}

.question-option:hover {
  background: var(--surface-muted);
  border-color: rgba(15, 23, 42, 0.22);
}

.question-option:has(input:checked) {
  background: var(--accent-soft);
  border-color: var(--accent);
}

.question-option input {
  margin: 3px 0 0;
  accent-color: var(--accent);
  flex-shrink: 0;
  width: 15px;
  height: 15px;
  cursor: pointer;
}

.option-text {
  font-size: 0.92rem;
  line-height: 1.5;
  color: var(--ink);
}

.written-answer {
  display: block;
  width: 100%;
  padding: 10px 12px;
  border: 1px solid var(--line-strong);
  border-radius: 10px;
  font-size: 0.92rem;
  line-height: 1.6;
  color: var(--ink);
  resize: vertical;
}

@media (max-width: 520px) {
  .question-options.binary {
    grid-template-columns: 1fr;
  }
}
</style>
