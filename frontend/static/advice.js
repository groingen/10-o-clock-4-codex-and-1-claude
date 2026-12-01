async function submitAdvice(element, extra = {}) {
  const { endpoint, csrf, siteId, resource, month, adviceCode } = element.dataset;
  const response = await fetch(endpoint, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf },
    body: JSON.stringify({ site_id: Number(siteId), resource, month, advice_code: adviceCode, ...extra }),
  });
  return { response, body: await response.json() };
}

export function bindAdvice() {
  document.addEventListener('click', async event => {
    const button = event.target.closest('[data-next-advice]');
    if (!button || button.disabled) return;
    const panel = button.closest('[data-signal-advice]');
    const status = panel.querySelector('[data-advice-status]');
    status.hidden = true;
    button.disabled = true;
    try {
      const { response, body } = await submitAdvice(panel);
      if (!response.ok && !body.advice) throw new Error(body.error);
      const { current, has_next: hasNext } = body.advice;
      panel.dataset.adviceCode = current?.code || '';
      panel.querySelector('[data-advice-title]').textContent = current?.title || 'Нужна ручная проверка';
      const detail = panel.querySelector('[data-advice-detail]');
      detail.textContent = current?.detail || '';
      detail.hidden = !current;
      const evidence = panel.querySelector('[data-advice-evidence]');
      const average = current?.evidence?.average;
      evidence.hidden = average == null;
      evidence.textContent = average == null ? '' : 'По выполненным проверкам, оценка ' + average.toLocaleString('ru-RU') + ' из 5';
      button.hidden = !hasNext;
      status.textContent = response.ok ? 'Совет обновлён.' : body.error;
    } catch (error) {
      status.textContent = error instanceof TypeError ? 'Не удалось обновить совет.' : error.message;
    } finally {
      status.hidden = false;
      button.disabled = false;
    }
  });

  document.addEventListener('submit', async event => {
    const form = event.target;
    if (!form.matches('[data-advice-feedback]')) return;
    event.preventDefault();
    const button = form.querySelector('button[type="submit"]');
    if (button.disabled) return;
    button.disabled = true;
    const status = form.parentElement.querySelector('[data-feedback-status]');
    try {
      const { response, body } = await submitAdvice(form, { stars: Number(form.elements.stars.value) });
      if (!response.ok) throw new Error(body.error);
      status.textContent = 'Оценка сохранена.';
      form.hidden = true;
    } catch (error) {
      status.textContent = error instanceof TypeError ? 'Не удалось сохранить оценку.' : error.message;
    } finally {
      button.disabled = false;
    }
  });
}
