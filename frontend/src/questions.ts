type QuestionBase = { id: string; version: number; stem: string }
export type ChoiceQuestion = QuestionBase & {
  type: 'single_choice' | 'true_false'
  options: { id: string; text: string }[]
}
export type WrittenQuestion = QuestionBase & { type: 'fill_blank' | 'short_answer' }
export type Question = ChoiceQuestion | WrittenQuestion

export function usesOptions(question: Question): question is ChoiceQuestion {
  return question.type === 'single_choice' || question.type === 'true_false'
}

export function answerFor(question: Question, value: string) {
  const identity = { question_id: question.id, version: question.version }
  return usesOptions(question) ? { ...identity, option_id: value } : { ...identity, text: value.trim() }
}
