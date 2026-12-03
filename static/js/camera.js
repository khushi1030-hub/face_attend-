(() => {
  const csrf = () => window.getCookie?.('csrftoken') || document.querySelector('input[name="csrfmiddlewaretoken"]')?.value || document.querySelector('meta[name="csrf-token"]')?.content || '';
  const setStatus = (element, kind, title, detail) => {
    if (!element) return;
    element.className = `recognition-status status-${kind}`;
    element.replaceChildren();
    const indicator = document.createElement('span');
    indicator.className = 'status-indicator';
    const content = document.createElement('div');
    const heading = document.createElement('strong');
    heading.textContent = title;
    const description = document.createElement('p');
    description.textContent = detail;
    content.append(heading, description);
    element.append(indicator, content);
  };
  const cameraError = (error) => {
    if (error?.name === 'NotAllowedError' || error?.name === 'PermissionDeniedError') return 'Unable to access camera. Please allow camera permission and try again.';
    if (error?.name === 'NotFoundError') return 'No camera found. Connect a camera and try again.';
    if (error?.name === 'NotReadableError') return 'The camera is busy in another application. Close it and try again.';
    if (error?.message?.includes('not supported')) return error.message;
    return 'Camera unavailable. Check your browser and camera connection, then try again.';
  };
  const getCamera = async () => {
    if (!navigator.mediaDevices?.getUserMedia) throw new Error('WebRTC camera access is not supported by this browser.');
    return navigator.mediaDevices.getUserMedia({ video: { facingMode: 'user', width: { ideal: 1280 }, height: { ideal: 720 } }, audio: false });
  };

  const attendanceVideo = document.getElementById('attendance-video');
  const startAttendance = document.getElementById('camera-start');
  if (attendanceVideo && startAttendance) {
    const stop = document.getElementById('camera-stop');
    const placeholder = document.getElementById('attendance-placeholder');
    const state = document.getElementById('camera-state');
    const status = document.getElementById('recognition-status');
    const canvas = document.getElementById('attendance-capture');
    const count = document.getElementById('scan-count');
    const exitCount = document.getElementById('exit-scan-count');
    const modeAutoBtn = document.getElementById('mode-auto-btn');
    const modeEntryBtn = document.getElementById('mode-entry-btn');
    const modeExitBtn = document.getElementById('mode-exit-btn');

    let stream = null, timer = null, busy = false, scans = 0, exitScans = 0;
    let heldRoll = '';

    const updateModeUI = (mode) => {
      if (typeof window.switchScanMode === 'function') {
        window.switchScanMode(mode);
      }
    };

    modeAutoBtn?.addEventListener('click', () => updateModeUI('auto'));
    modeEntryBtn?.addEventListener('click', () => updateModeUI('entry'));
    modeExitBtn?.addEventListener('click', () => updateModeUI('exit'));

    const stopCamera = () => {
      if (timer) window.clearInterval(timer);
      timer = null;
      heldRoll = '';
      stream?.getTracks().forEach((track) => track.stop());
      stream = null; attendanceVideo.srcObject = null;
      startAttendance.classList.remove('hidden'); stop?.classList.add('hidden'); placeholder?.classList.remove('hidden');
      state?.classList.remove('active'); state?.classList.add('off'); if (state) state.innerHTML = '<i></i> CAMERA OFF';
      setStatus(status, 'idle', 'Camera paused', 'Start the camera to begin scanning.');
    };
    const scan = async () => {
      if (busy || !stream || attendanceVideo.readyState < 2) return;
      busy = true;
      const activeMode = document.getElementById('current-scan-mode')?.value || 'auto';
      const lectureId = document.getElementById('selected-lecture-id')?.value || '';
      setStatus(status, 'scanning', activeMode === 'exit' ? 'Scanning departing face…' : 'Scanning face…', 'Comparing against verified student profiles.');
      canvas.width = attendanceVideo.videoWidth || 640; canvas.height = attendanceVideo.videoHeight || 480;
      canvas.getContext('2d').drawImage(attendanceVideo, 0, 0, canvas.width, canvas.height);
      try {
        const response = await fetch('/attendance/recognize/', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrf(), 'X-Requested-With': 'XMLHttpRequest' },
          body: JSON.stringify({
            image: canvas.toDataURL('image/jpeg', .82),
            mode: activeMode,
            lecture_id: lectureId || null,
            hold_roll: activeMode === 'auto' ? heldRoll : '',
          })
        });
        const payload = await response.json();
        const times = [
          payload.entry_time ? `Entry: ${payload.entry_time}` : '',
          payload.exit_time ? `Exit: ${payload.exit_time}` : '',
          payload.total_time_spent && payload.exit_time ? `Duration: ${payload.total_time_spent}` : '',
          payload.email_notified ? 'Email sent' : '',
        ].filter(Boolean).join(' · ');
        const detail = [payload.message, payload.roll_number, payload.date, times || payload.time].filter(Boolean).join(' · ');

        if (!payload.recognized) {
          // A frame without a recognized student clears the continuous-presence hold so returning later counts as re-detection.
          heldRoll = '';
          if (payload.message?.toLowerCase().includes('no face')) {
            setStatus(status, 'warning', 'No face detected.', 'Please position your face inside the detection frame.');
          } else if (payload.message?.toLowerCase().includes('multiple')) {
            setStatus(status, 'warning', 'Multiple faces detected.', 'Please make sure only one student is visible.');
          } else {
            setStatus(status, response.ok ? 'warning' : 'error', payload.message || 'Student not recognized.', 'Try again with one face clearly inside the guide.');
          }
        } else {
          heldRoll = payload.roll_number || '';
          if (payload.action === 'entry' && payload.attendance_marked) {
            scans += 1; if (count) count.textContent = scans;
            setStatus(status, 'warning', `◷ ${payload.student_name} (Pending Exit)`, detail);
          } else if (payload.action === 'exit' && payload.attendance_marked) {
            exitScans += 1;
            if (exitCount) exitCount.textContent = exitScans;
            const kind = payload.status === 'Present' ? 'success' : payload.status === 'Pending' ? 'warning' : 'error';
            const prefix = payload.status === 'Present' ? '✓' : payload.status === 'Pending' ? '◷' : '✕';
            setStatus(status, kind, `${prefix} ${payload.student_name} (${payload.status})`, detail);
          } else if (payload.action === 'entry_closed' || payload.action === 'entry_not_open') {
            setStatus(status, 'error', `✕ ${payload.student_name} (Entry Closed)`, detail);
          } else if (payload.action === 'cooldown' || payload.action === 'still_present' || payload.action === 'already_entered' || payload.action === 'completed_pending') {
            setStatus(status, 'warning', `${payload.student_name} · ${payload.status || 'Pending'}`, detail);
          } else if (payload.action === 'completed') {
            setStatus(status, payload.status === 'Present' ? 'success' : 'warning', `${payload.student_name} (${payload.status})`, detail);
          } else {
            setStatus(status, response.ok ? 'warning' : 'error', payload.student_name || 'Notice', detail);
          }
        }
      } catch (error) { setStatus(status, 'error', 'Frame processing error', 'The server could not process this frame. Please try again.'); }
      finally { busy = false; }
    };
    startAttendance.addEventListener('click', async () => {
      try {
        stream = await getCamera(); attendanceVideo.srcObject = stream; await attendanceVideo.play(); placeholder?.classList.add('hidden'); startAttendance.classList.add('hidden'); stop?.classList.remove('hidden'); state?.classList.add('active'); state?.classList.remove('off'); if (state) state.innerHTML = '<i></i> CAMERA ACTIVE'; setStatus(status, 'scanning', 'Camera active', 'Keep one face centered in the detection frame.'); timer = window.setInterval(scan, 3000); scan();
      } catch (error) { setStatus(status, 'error', 'Unable to access camera', cameraError(error)); }
    });
    stop?.addEventListener('click', stopCamera);
    window.addEventListener('pagehide', stopCamera);
  }

  const registrationVideo = document.getElementById('registration-video');
  if (registrationVideo) {
    const start = document.querySelector('[data-action="start-registration-camera"]');
    const capture = document.querySelector('[data-action="capture-student-face"]');
    const status = document.getElementById('registration-camera-status');
    const placeholder = document.getElementById('registration-placeholder');
    const canvas = document.getElementById('registration-capture');
    const input = document.getElementById('webcam-image');
    const preview = document.getElementById('capture-preview');
    const upload = document.getElementById('id_profile_image');
    let stream = null;
    const stopRegistrationCamera = () => {
      stream?.getTracks().forEach((track) => track.stop());
      stream = null; registrationVideo.srcObject = null; placeholder?.classList.remove('hidden');
      if (capture) capture.disabled = true;
      if (start) start.textContent = 'Start camera';
      if (status) status.textContent = 'Camera not started';
    };
    start?.addEventListener('click', async () => {
      if (stream) { stopRegistrationCamera(); return; }
      try { stream = await getCamera(); registrationVideo.srcObject = stream; await registrationVideo.play(); placeholder?.classList.add('hidden'); capture.disabled = false; status.textContent = 'Camera active — ready to capture'; start.textContent = 'Stop camera'; }
      catch (error) { status.textContent = cameraError(error); }
    });
    capture?.addEventListener('click', () => {
      if (!stream) return;
      canvas.width = registrationVideo.videoWidth || 640; canvas.height = registrationVideo.videoHeight || 480; canvas.getContext('2d').drawImage(registrationVideo, 0, 0, canvas.width, canvas.height); input.value = canvas.toDataURL('image/jpeg', .9); preview?.classList.remove('hidden'); status.textContent = 'Face captured — submit to validate'; capture.disabled = true;
    });
    document.querySelector('[data-action="retake-student-photo"]')?.addEventListener('click', () => { input.value = ''; preview?.classList.add('hidden'); capture.disabled = !stream; status.textContent = stream ? 'Camera active — ready to capture' : 'Camera not started'; });
    document.querySelectorAll('[data-photo-mode]').forEach((tab) => tab.addEventListener('click', () => {
      document.querySelectorAll('[data-photo-mode]').forEach((item) => item.classList.toggle('active', item === tab));
      document.querySelectorAll('[data-photo-panel]').forEach((panel) => panel.classList.toggle('hidden', panel.dataset.photoPanel !== tab.dataset.photoMode));
      if (tab.dataset.photoMode === 'camera') { if (upload) upload.value = ''; }
      else { input.value = ''; preview?.classList.add('hidden'); if (stream) stopRegistrationCamera(); }
    }));
    window.addEventListener('pagehide', stopRegistrationCamera);
  }
})();
