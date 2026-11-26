const pilot = document.querySelector('#pwa-sensor-pilot');
if (pilot) {
  const field = name => pilot.querySelector('[data-' + name + ']');
  const post = async (url, ticket, body) => {
    const response = await fetch(url, {
      method: 'POST',
      headers: { Authorization: 'Bearer ' + ticket, 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    if (!response.ok) throw new Error('Pilot request failed');
  };
  let active = false;
  let location = null;
  let motion = null;
  let watch = null;
  let accelerometer = null;
  let lastImpact = -30000;
  let interval = null;
  let deadline = 0;
  let phase = 'active';
  let wakeLock;
  let lastSample = 0;
  let torchEnabled = false;
  let torchStream = null;
  let torchTimer = null;
  let torchRequest = 0;

  function releaseTorch() {
    torchRequest++;
    clearTimeout(torchTimer);
    torchStream?.getTracks().forEach(track => track.stop());
    torchStream = null;
  }

  async function openTorchCamera() {
    const stream = await navigator.mediaDevices.getUserMedia({
      video: { facingMode: { ideal: 'environment' } }, audio: false,
    });
    const track = stream.getVideoTracks()[0];
    const torch = track?.getCapabilities?.().torch;
    if (torch === true || (Array.isArray(torch) && torch.includes(true))) return { stream, track };
    stream.getTracks().forEach(item => item.stop());
    throw new Error('Torch unsupported');
  }

  field('enable-torch').addEventListener('click', async () => {
    if (torchEnabled) {
      torchEnabled = false;
      releaseTorch();
      field('enable-torch').textContent = 'אפשר פנס בעת חבטה';
      field('torch-status').textContent = 'הפנס האוטומטי כבוי.';
      return;
    }
    field('enable-torch').disabled = true;
    try {
      const { stream } = await openTorchCamera();
      stream.getTracks().forEach(track => track.stop());
      torchEnabled = true;
      field('enable-torch').textContent = 'בטל הפעלה אוטומטית של הפנס';
      field('torch-status').textContent = 'הפנס יידלק עד 10 שניות בעת חבטה כשהבדיקה גלויה.';
    } catch {
      field('torch-status').textContent = 'הגישה למצלמה לא אושרה או שהפנס אינו זמין בדפדפן הזה.';
    } finally {
      field('enable-torch').disabled = false;
    }
  });

  async function turnOnTorch() {
    if (!torchEnabled) return;
    const request = ++torchRequest;
    try {
      const { stream, track } = await openTorchCamera();
      if (request !== torchRequest || !active || document.hidden) {
        stream.getTracks().forEach(item => item.stop());
        return;
      }
      torchStream = stream;
      torchTimer = setTimeout(releaseTorch, 10000);
      await track.applyConstraints({ advanced: [{ torch: true }] });
      if (request === torchRequest && track.getSettings().torch === false) throw new Error('Torch stayed off');
    } catch {
      if (request !== torchRequest) return;
      releaseTorch();
      field('torch-status').textContent = 'הפנס לא נדלק. התראת החבטה מטופלת בנפרד.';
    }
  }

  function publish(state, mark = false) {
    if (!pilot.dataset.reportTicket) return;
    const fresh = location !== null && Date.now() - location.timestamp <= 15000;
    let sample;
    if (mark || (active && Date.now() - lastSample >= 10000 && (fresh || motion !== null))) {
      lastSample = Date.now();
      const coords = fresh ? location.coords : {};
      sample = {
        latitude: coords.latitude, longitude: coords.longitude, accuracy: coords.accuracy,
        height: coords.altitude, height_accuracy: coords.altitudeAccuracy,
        speed_kmh: Number.isFinite(coords.speed) ? coords.speed * 3.6 : null,
        heading_deg: coords.heading, acceleration_g: motion,
        place: mark ? field('place').value.trim() : '',
        temperature_c: mark && field('temp').value !== '' ? field('temp').valueAsNumber : null,
      };
    }
    post(pilot.dataset.statusUrl, pilot.dataset.reportTicket, {
      state, location_permission: location !== null, activity_permission: false,
      notification_permission: window.Notification?.permission === 'granted',
      location_fix: fresh, altitude: fresh && Number.isFinite(location.coords.altitude),
      speed: fresh && Number.isFinite(location.coords.speed),
      heading: fresh && Number.isFinite(location.coords.heading),
      pressure: false, steps: false, temperature: false, accelerometer: motion !== null,
      sample,
    }).then(() => { if (mark) field('alert').textContent = 'נקודת הציון נשמרה.'; })
      .catch(() => { if (active) field('state').textContent = 'הבדיקה פעילה, העדכון למנהל לא התקבל'; });
  }

  function showImpact() {
    const now = performance.now();
    if (!active || document.hidden || now - lastImpact < 30000) return;
    lastImpact = now;
    field('alert').textContent = 'זוהתה חבטה אפשרית במכשיר. האם הכול בסדר?';
    sendAlert('impact');
    turnOnTorch();
  }

  function sendAlert(eventKind) {
    if (!pilot.dataset.impactTicket) return;
    post(pilot.dataset.impactUrl, pilot.dataset.impactTicket, {
      event_id: crypto.randomUUID(), report_ticket: pilot.dataset.reportTicket, event_kind: eventKind,
    }).then(() => { field('alert').textContent += ' האירוע נקלט במערכת.'; })
      .catch(() => { field('alert').textContent += ' האירוע לא אושר במערכת. פנו למנהל אם נדרשת עזרה.'; });
  }

  function tick() {
    if (deadline && Date.now() >= deadline) {
      deadline = 0;
      if (phase === 'check_pending') {
        phase = 'no_response';
        field('state').textContent = 'לא התקבל אישור מצב';
        sendAlert('no_response');
      } else {
        phase = 'check_pending';
        deadline = Date.now() + 120000;
        field('check').hidden = false;
      }
    }
    publish(phase);
  }

  field('start').addEventListener('click', () => {
    active = true;
    phase = 'active';
    lastSample = 0;
    location = null;
    motion = null;
    navigator.wakeLock?.request('screen').then(lock => {
      if (active && !document.hidden) wakeLock = lock;
      else lock.release().catch(() => {});
    }).catch(() => {});
    field('start').disabled = true;
    field('stop').disabled = false;
    field('state').textContent = 'הבדיקה פעילה כל עוד המסך גלוי';
    if (navigator.geolocation) {
      watch = navigator.geolocation.watchPosition(position => {
        location = position;
        const {latitude, longitude, accuracy, altitude, altitudeAccuracy, speed, heading} = position.coords;
        field('location').textContent = latitude.toFixed(5) + ', ' + longitude.toFixed(5) + ' · דיוק ' + Math.round(accuracy) + ' מ׳';
        field('altitude').textContent = Number.isFinite(altitude) ? altitude.toFixed(1) + ' מ׳'
          + (Number.isFinite(altitudeAccuracy) ? ' · דיוק ' + Math.round(altitudeAccuracy) + ' מ׳' : '') : 'אין קריאה';
        field('speed').textContent = Number.isFinite(speed) ? (speed * 3.6).toFixed(1) + ' קמ״ש' : 'אין קריאה';
        field('heading').textContent = Number.isFinite(heading) ? heading.toFixed(0) + '° מצפון' : 'אין קריאה';
      }, () => {
        location = null;
        field('location').textContent = 'מיקום אינו זמין כרגע';
        for (const name of ['altitude', 'speed', 'heading']) field(name).textContent = '—';
      },
      { enableHighAccuracy: true, maximumAge: 0, timeout: 15000 });
    }
    try {
      accelerometer = new Accelerometer({ frequency: 30 });
      accelerometer.addEventListener('reading', () => {
        if (!active || document.hidden) return;
        motion = Math.hypot(accelerometer.x, accelerometer.y, accelerometer.z) / 9.80665;
        field('motion').textContent = motion.toFixed(1) + ' g';
        if (motion >= 3.5) showImpact();
      });
      accelerometer.addEventListener('error', () => { motion = null; field('motion').textContent = 'תאוצה אינה זמינה'; });
      accelerometer.start();
    } catch {
      field('motion').textContent = 'תאוצה אינה זמינה';
    }
    if (field('roof')) field('roof').disabled = false;
    if (field('mark')) field('mark').disabled = false;
    if (field('simulate')) field('simulate').disabled = !pilot.dataset.impactTicket;
    interval = setInterval(tick, 5000);
    tick();
  });

  function stop() {
    if (!active) return;
    active = false;
    wakeLock?.release().catch(() => {});
    wakeLock = null;
    releaseTorch();
    clearInterval(interval);
    if (watch !== null) navigator.geolocation.clearWatch(watch);
    watch = null;
    accelerometer?.stop();
    accelerometer = null;
    deadline = 0;
    field('check').hidden = true;
    field('start').disabled = false;
    field('stop').disabled = true;
    if (field('roof')) field('roof').disabled = true;
    if (field('mark')) field('mark').disabled = true;
    if (field('simulate')) field('simulate').disabled = true;
    field('state').textContent = 'הבדיקה הסתיימה';
    publish('stopped');
  }
  field('stop').addEventListener('click', stop);
  field('mark')?.addEventListener('click', () => {
    if (!field('temp').reportValidity()) return;
    if (field('place').value.trim() || field('temp').value !== '') publish(phase, true);
  });
  field('simulate')?.addEventListener('click', () => {
    field('alert').textContent = 'הדמיית נפילה הופעלה.';
    sendAlert('simulated_fall');
    turnOnTorch();
  });
  field('leave').addEventListener('click', stop);
  field('roof')?.addEventListener('click', () => {
    deadline = Date.now() + 120000;
    field('roof').disabled = true;
    field('state').textContent = 'בדיקת גג התחילה. בקשת אישור תופיע בעוד שתי דקות.';
  });
  field('okay').addEventListener('click', () => {
    phase = 'active';
    deadline = Date.now() + 120000;
    field('check').hidden = true;
    tick();
  });
  field('help').addEventListener('click', () => {
    phase = 'help';
    deadline = 0;
    field('check').hidden = true;
    field('state').textContent = 'בקשת עזרה מועברת לדף המנהל';
    sendAlert('help');
    tick();
  });
  document.addEventListener('visibilitychange', () => { if (document.hidden) stop(); });
  window.addEventListener('pagehide', stop);
}
