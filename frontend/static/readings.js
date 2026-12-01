export function bindReadingForm(form) {
  if (!form) return;
  const { value, start_date: startDate, start_value: startValue, previous_final: oldMeter,
    site_code: site, resource, month, csrf } = form.elements;
  function requireClosingReading() {
    value.required = Boolean(oldMeter.value.trim() || !startDate.value || !startValue.value.trim());
  }
  for (const input of [startDate, startValue, oldMeter]) input.addEventListener('input', requireClosingReading);
  requireClosingReading();

  const widget = form.querySelector('[data-meter-ocr]');
  const file = widget.querySelector('[data-meter-photo]');
  const read = widget.querySelector('[data-meter-read]');
  const apply = widget.querySelector('[data-meter-apply]');
  const output = widget.querySelector('[data-meter-value]');
  const result = widget.querySelector('[data-meter-result]');
  const status = widget.querySelector('[data-meter-status]');
  let pending;
  let candidate;
  let photoReading;

  function say(message, error = false) {
    status.textContent = message;
    status.hidden = !message;
    status.classList.toggle('up', error);
  }

  function reset() {
    if (!file) return;
    pending?.abort();
    pending = null;
    candidate = null;
    result.hidden = true;
    read.disabled = !file.files.length;
    say('');
  }

  function syncResource() {
    widget.hidden = (resource?.value || widget.dataset.resource) !== 'water';
  }

  function clearPhotoReading() {
    if (photoReading) value.value = '';
    photoReading = undefined;
  }

  function resetContext() {
    clearPhotoReading();
    if (file) file.value = '';
    syncResource();
    reset();
  }
  for (const input of [site, resource, month]) input?.addEventListener('change', resetContext);
  syncResource();
  if (!file) return;
  value.addEventListener('input', () => {
    if (photoReading === 'applied') photoReading = 'corrected';
  });
  file.addEventListener('change', () => {
    if (photoReading === 'applied') clearPhotoReading();
    reset();
  });

  read.addEventListener('click', async () => {
    reset();
    const photo = file.files[0];
    if (!photo) return;
    if (photo.size > 3_500_000) {
      say('Фото превышает 3,5 МБ. Обрежьте его до табло или уменьшите качество.', true);
      return;
    }
    const request = new AbortController();
    pending = request;
    const body = new FormData();
    body.append('photo', photo);
    read.disabled = true;
    say('Распознаём фото…');
    try {
      const response = await fetch(widget.dataset.endpoint, {
        method: 'POST', headers: { 'X-CSRF-Token': csrf.value }, body, signal: request.signal,
      });
      const payload = await response.json();
      if (pending !== request) return;
      if (!response.ok) {
        say(payload.error || 'Не удалось распознать фото.', true);
        return;
      }
      candidate = payload.reading;
      output.textContent = candidate + ' ' + payload.unit;
      result.hidden = false;
      say(payload.low_confidence ? 'Цифры распознаны с низкой уверенностью. Сверьте их с табло.' :
        'Сверьте целые кубометры с фото. Дробную часть можно дописать вручную.');
    } catch {
      if (pending === request) say('Ошибка распознавания. Повторите попытку или введите показание вручную.', true);
    } finally {
      if (pending === request) {
        pending = null;
        read.disabled = false;
      }
    }
  });

  apply.addEventListener('click', () => {
    if (candidate == null) return;
    value.value = String(Number(candidate));
    photoReading = 'applied';
    value.focus();
  });
}
