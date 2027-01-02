import { useEffect, useState } from 'react';
import { fetchApi } from '../api/client';

export default function StarterQuestions({ workspaceId, hidden, onChoose }) {
  const [questions, setQuestions] = useState([]);
  useEffect(() => {
    let active = true;
    async function load() {
      try {
        const items = await fetchApi(`/workspaces/${encodeURIComponent(workspaceId)}/questions`);
        if (active && Array.isArray(items))
          setQuestions(items.filter((q) => typeof q === 'string'));
      } catch {
        /* An unavailable suggestion service must not interrupt chat. */
      }
    }
    load();
    return () => {
      active = false;
    };
  }, [workspaceId]);
  if (hidden || !questions.length) return null;
  return (
    <section className="starter-questions" aria-label="Suggested questions">
      {questions.map((question) => (
        <button type="button" key={question} onClick={() => onChoose(question)}>
          {question}
        </button>
      ))}
    </section>
  );
}
