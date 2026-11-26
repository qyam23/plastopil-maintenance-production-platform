const pilotPanel = document.querySelector('[data-sensor-pilot]');
if (pilotPanel) {
  const results = pilotPanel.querySelector('[data-pilot-results]');
  const summary = pilotPanel.querySelector('[data-pilot-summary]');
  const historySelect = pilotPanel.querySelector('[data-pilot-history-select]');
  const history = pilotPanel.querySelector('[data-pilot-history]');
  const states = {
    active: 'בדיקת הטלפון התחילה',
    stopped: 'הבדיקה הסתיימה',
    check_pending: 'ממתין לאישור מצב מהטלפון',
    no_response: 'לא התקבל אישור מצב',
    impact: 'נמדדה חבטה אפשרית במכשיר',
    help: 'המדווח ביקש עזרה',
    waiting: 'דיווח נפתח · ממתין למדידות מהטלפון',
  };
  const fields = {
    location_permission: 'מיקום מדויק',
    activity_permission: 'פעילות גופנית',
    notification_permission: 'התראות',
    location_fix: 'קריאת מיקום',
    pressure: 'לחץ אוויר',
    altitude: 'קריאת גובה',
    speed: 'מהירות תנועה',
    heading: 'כיוון התקדמות',
    steps: 'צעדים',
    temperature: 'טמפרטורת סביבה',
    accelerometer: 'תאוצה',
  };
  async function refreshHistory() {
    const url = historySelect.value;
    if (!url) { history.replaceChildren(); return; }
    try {
      const response = await fetch(url, { cache: 'no-store' });
      if (!response.ok || response.redirected) throw new Error('History unavailable');
      const samples = await response.json();
      if (url !== historySelect.value) return;
      const measure = (label, value, unit) => Number.isFinite(value) ? label + ' ' + value.toFixed(1) + unit : '';
      const rows = samples.map(sample => {
        const row = document.createElement('li');
        row.textContent = [
          new Date(sample.time).toLocaleTimeString('he-IL', { timeZone: 'Asia/Jerusalem' }),
          sample.place,
          Number.isFinite(sample.latitude) && Number.isFinite(sample.longitude)
            ? sample.latitude.toFixed(5) + ', ' + sample.longitude.toFixed(5) : '',
          measure('דיוק מיקום', sample.accuracy, ' מ׳'),
          measure('גובה', sample.height, ' מ׳'),
          measure('דיוק גובה', sample.height_accuracy, ' מ׳'),
          measure('מהירות', sample.speed_kmh, ' קמ״ש'),
          measure('כיוון', sample.heading_deg, '° מצפון'),
          measure('תאוצה', sample.acceleration_g, 'g'),
          measure('טמפרטורה ידנית', sample.temperature_c, '°C'),
        ].filter(Boolean).join(' · ');
        return row;
      });
      if (!rows.length) {
        const row = document.createElement('li');
        row.textContent = 'טרם נשמרו מדידות לקריאה.';
        rows.push(row);
      }
      history.replaceChildren(...rows);
    } catch {
      if (url !== historySelect.value) return;
      const row = document.createElement('li');
      row.textContent = 'לא ניתן לרענן את היסטוריית המדידות.';
      history.replaceChildren(row);
    }
  }
  historySelect.addEventListener('change', refreshHistory);
  async function refreshPilotStatus() {
    try {
      const response = await fetch(pilotPanel.dataset.sensorPilot, { cache: 'no-store' });
      if (!response.ok || response.redirected) throw new Error('Status unavailable');
      const entries = Object.entries(await response.json()).sort(([left], [right]) => Number(right) - Number(left));
      const selected = historySelect.value;
      historySelect.replaceChildren(new Option('בחרו קריאה', ''), ...entries.map(([id, entry]) =>
        new Option('קריאה #' + id + ' · ' + (entry.reporter_name || 'שם מדווח חסר'), entry.samples_url)));
      historySelect.disabled = !entries.length;
      historySelect.value = entries.some(([, entry]) => entry.samples_url === selected)
        ? selected : entries[0]?.[1].samples_url || '';
      results.replaceChildren();
      for (const [reportId, entry] of entries) {
        const row = document.createElement('li');
        const link = document.createElement('a');
        link.href = entry.report_url;
        link.textContent = 'קריאה #' + reportId + ' · ' + (entry.reporter_name || 'שם מדווח חסר')
          + (entry.device_label ? ' · ' + entry.device_label : '');
        const detail = document.createElement('p');
        const state = states[entry.state];
        const time = entry.updated_at && new Date(entry.updated_at).toLocaleTimeString('he-IL', { timeZone: 'Asia/Jerusalem' });
        detail.textContent = state + (time ? ' · עדכון אחרון ' + time : '')
          + (entry.stale && entry.state !== 'stopped' ? ' · אין עדכון טרי מהטלפון' : '');
        const checks = document.createElement('p');
        checks.textContent = Object.entries(fields).map(([field, label]) =>
          label + ' ' + (entry[field] ? '✓' : '—')).join(' · ');
        row.append(link, detail, checks);
        results.append(row);
      }
      summary.textContent = entries.length ? 'חיווי פיילוט · ✓ התקבל או אושר · — טרם התקבל או אושר'
        : 'טרם התקבל סטטוס בדיקה לקריאה פתוחה';
      await refreshHistory();
    } catch {
      summary.textContent = 'לא ניתן לרענן את חיווי הטלפונים כרגע';
    } finally {
      setTimeout(refreshPilotStatus, 5000);
    }
  }
  refreshPilotStatus();
}

const impactPanel = document.querySelector('[data-pilot-impacts]');
if (impactPanel) {
  const list = impactPanel.querySelector('[data-impact-results]');
  const status = impactPanel.querySelector('[data-impact-status]');
  async function refreshImpacts() {
    try {
      const response = await fetch(impactPanel.dataset.pilotImpacts, { cache: 'no-store' });
      if (!response.ok || response.redirected) throw new Error('Impact status unavailable');
      const impacts = await response.json();
      list.replaceChildren(...impacts.map(impact => {
        const entry = document.createElement('li');
        const time = new Date(impact.created_at).toLocaleString('he-IL', { timeZone: 'Asia/Jerusalem' });
        const association = impact.report_id ? 'קריאה #' + impact.report_id : 'ללא קריאה משויכת';
        const label = { impact: 'חבטה אפשרית', help: 'בקשת עזרה', no_response: 'בדיקת גג ללא מענה',
          simulated_fall: 'הדמיית נפילה' }[impact.event_kind];
        entry.textContent = label + ' · ' + impact.reporter_name + ' · '
          + (impact.device_label || 'מכשיר ארגוני') + ' · ' + association + ' · ' + time;
        return entry;
      }));
      status.textContent = impacts.length ? 'אירועי פיילוט אחרונים' : 'טרם התקבלו התראות';
    } catch {
      status.textContent = 'לא ניתן לרענן את התראות החבטה כרגע';
    } finally {
      setTimeout(refreshImpacts, 5000);
    }
  }
  refreshImpacts();
}
