import { useEffect, useId, useRef, useState, type FormEvent } from 'react';
import { ChevronLeft, ChevronRight, LoaderCircle, MessageCircleQuestion } from 'lucide-react';
import type { AskPrompt, ExternalAnswerGroup } from './chat';

type Answer = { selected: string | null; other: string };
const empty: Answer = { selected: null, other: '' };
const answered = (answer: Answer | undefined) => Boolean(answer && (answer.selected !== null || answer.other.trim()));

export default function AskUserPanel({ prompt, onAnswer, disabled = false }: {
  prompt: AskPrompt;
  onAnswer: (answers: ExternalAnswerGroup[]) => Promise<void>;
  disabled?: boolean;
}) {
  const panelId = useId();
  const heading = useRef<HTMLHeadingElement>(null);
  const [index, setIndex] = useState(0);
  const [answers, setAnswers] = useState<Record<number, Answer>>({});
  const [submitting, setSubmitting] = useState(false);
  const locked = disabled || submitting;
  const [error, setError] = useState<string>();
  const total = prompt.questions.length;
  const isLast = index === total - 1;
  const question = prompt.questions[index];
  const answer = answers[index] ?? empty;
  const previews = question.options.filter((option) => option.preview);

  useEffect(() => { heading.current?.focus({ preventScroll: true }); }, [index]);

  function update(next: Answer) {
    setAnswers((current) => ({ ...current, [index]: next }));
    setError(undefined);
  }

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (!isLast || !answered(answer) || locked) return;
    const missing = prompt.questions.findIndex((_, position) => !answered(answers[position]));
    if (missing >= 0) {
      setIndex(missing);
      setError('请先回答这道题，再提交全部回答。');
      return;
    }
    const groups = new Map<string, ExternalAnswerGroup>();
    prompt.questions.forEach(({ callId, question: text }, position) => {
      const item = answers[position];
      const custom = item.other.trim();
      const group = groups.get(callId) ?? { call_id: callId, answers: [] };
      group.answers.push({
        question: text,
        selected: item.selected === null ? [] : [item.selected],
        other: custom || null,
      });
      groups.set(callId, group);
    });
    setSubmitting(true);
    setError(undefined);
    try {
      await onAnswer([...groups.values()]);
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : '答复提交失败，请重试。');
      setSubmitting(false);
    }
  }

  return <form className="composer-panel ask-panel" aria-labelledby={`${panelId}-title`} onSubmit={(event) => void submit(event)}>
    <header className="composer-panel-header">
      <h2 id={`${panelId}-title`}><MessageCircleQuestion size={17} aria-hidden="true" />询问用户</h2>
      {total > 1 && <span className="ask-nav">
        <button type="button" aria-label="上一题" disabled={index === 0 || locked} onClick={() => { setIndex(index - 1); setError(undefined); }}>
          <ChevronLeft size={15} aria-hidden="true" />
        </button>
        <span aria-label={`第 ${index + 1} 题，共 ${total} 题`}>{index + 1} / {total}</span>
        <button type="button" aria-label="下一题" disabled={isLast || locked} onClick={() => { setIndex(index + 1); setError(undefined); }}>
          <ChevronRight size={15} aria-hidden="true" />
        </button>
      </span>}
    </header>
    <div className="composer-panel-body ask-body" key={index}>
      <h3 id={`${panelId}-question`} ref={heading} tabIndex={-1}>{question.question}</h3>
      {question.context && <p className="ask-context">{question.context}</p>}
      <fieldset className="ask-options" disabled={locked} aria-labelledby={`${panelId}-question`}>
        {question.options.map((option) => <label className="ask-option" key={option.label}>
          <input name={`${panelId}-choice`} type="radio" checked={answer.selected === option.label}
            onChange={() => {
              update({ selected: option.label, other: '' });
              if (!isLast) setIndex(index + 1);
            }} />
          <span><strong>{option.label}</strong>{option.description && <small>{option.description}</small>}</span>
        </label>)}
        <label className="ask-custom">
          <span>自定义回答</span>
          <textarea className="ask-other" placeholder="也可以直接输入你的回答…" rows={2}
            value={answer.other} onChange={(event) => update({ selected: null, other: event.target.value })} />
        </label>
      </fieldset>
      {previews.length > 0 && <details className="ask-previews">
        <summary>比较选项预览</summary>
        <div>{previews.map((option) => <section key={option.label}><h3>{option.label}</h3><pre tabIndex={0}>{option.preview}</pre></section>)}</div>
      </details>}
    </div>
    {(error || isLast) && <footer className="composer-panel-footer">
      {error && <p className="composer-panel-error" role="alert">{error}</p>}
      {isLast && <button className="ask-submit" type="submit" disabled={!answered(answer) || locked}>
        {submitting ? <><LoaderCircle className="spin" size={16} aria-hidden="true" />提交中</> : '提交回答'}
      </button>}
    </footer>}
  </form>;
}
