document.addEventListener('DOMContentLoaded', () => {
  const dataNode = document.getElementById('attendance-chart-data');
  if (!dataNode) return;
  const data = JSON.parse(dataNode.textContent || '{}');
  const teal = '#53d6ca';
  const slate = '#496881';
  const grid = 'rgba(157,188,218,.10)';
  const muted = '#7f9ab0';
  const trend = document.getElementById('trend-chart');
  const trendEmpty = document.querySelector('[data-empty="trend"]');
  const drawTrend = () => {
    if (!trend || !data.labels?.length) {
      if (trendEmpty) trendEmpty.style.display = 'block';
      return;
    }
    const ctx = trend.getContext('2d');
    const width = trend.clientWidth || 560;
    const height = 220;
    const dpr = window.devicePixelRatio || 1;
    trend.width = width * dpr; trend.height = height * dpr; ctx.scale(dpr, dpr);
    const left = 34, right = width - 10, top = 15, bottom = height - 28;
    const values = [...(data.present || []), ...(data.absent || [])];
    const max = Math.max(...values, 1);
    const plotX = (index) => left + ((right - left) * (data.labels.length === 1 ? .5 : index / (data.labels.length - 1)));
    const plotY = (value) => bottom - ((bottom - top) * value / max);
    ctx.font = '10px system-ui';
    ctx.strokeStyle = grid; ctx.lineWidth = 1;
    for (let step = 0; step <= 3; step += 1) {
      const y = top + ((bottom - top) * step / 3);
      ctx.beginPath(); ctx.moveTo(left, y); ctx.lineTo(right, y); ctx.stroke();
      ctx.fillStyle = muted; ctx.textAlign = 'right'; ctx.fillText(String(Math.round(max - (max * step / 3))), left - 7, y + 3);
    }
    const drawLine = (series, color) => {
      ctx.beginPath();
      series.forEach((value, index) => { const x = plotX(index), y = plotY(value); index ? ctx.lineTo(x, y) : ctx.moveTo(x, y); });
      ctx.strokeStyle = color; ctx.lineWidth = 2; ctx.stroke();
      series.forEach((value, index) => { ctx.beginPath(); ctx.fillStyle = color; ctx.arc(plotX(index), plotY(value), 3, 0, Math.PI * 2); ctx.fill(); });
    };
    drawLine(data.present || [], teal); drawLine(data.absent || [], slate);
    ctx.fillStyle = muted; ctx.textAlign = 'center';
    data.labels.forEach((label, index) => ctx.fillText(label, plotX(index), height - 7));
  };
  drawTrend();
  window.addEventListener('resize', drawTrend);

  const amber = '#f5b86f';
  const red = '#f17d87';

  const drawLectureBars = () => {
    const canvas = document.getElementById('student-lecture-chart');
    const empty = document.querySelector('[data-empty="student-lecture"]');
    if (!canvas) return;
    const labels = data.lecture_labels || [];
    const present = data.lecture_present || [];
    const pending = data.lecture_pending || [];
    const absent = data.lecture_absent || [];
    const hasAny = [...present, ...pending, ...absent].some((v) => v > 0);
    if (!labels.length || !hasAny) {
      if (empty) empty.style.display = 'block';
      return;
    }
    if (empty) empty.style.display = 'none';
    const ctx = canvas.getContext('2d');
    const width = canvas.clientWidth || 520;
    const height = 220;
    const dpr = window.devicePixelRatio || 1;
    canvas.width = width * dpr; canvas.height = height * dpr; ctx.scale(dpr, dpr);
    const left = 34, right = width - 14, top = 16, bottom = height - 30;
    const max = Math.max(...present, ...pending, ...absent, 1);

    ctx.font = '10px system-ui';
    ctx.strokeStyle = grid; ctx.lineWidth = 1;
    for (let step = 0; step <= 3; step += 1) {
      const y = top + ((bottom - top) * step / 3);
      ctx.beginPath(); ctx.moveTo(left, y); ctx.lineTo(right, y); ctx.stroke();
      ctx.fillStyle = muted; ctx.textAlign = 'right';
      ctx.fillText(String(Math.round(max - (max * step / 3))), left - 7, y + 3);
    }

    const groupWidth = (right - left) / labels.length;
    const barW = Math.min(18, Math.max(8, (groupWidth - 24) / 3));
    labels.forEach((label, idx) => {
      const centerX = left + groupWidth * (idx + 0.5);
      const series = [
        { val: present[idx] || 0, color: teal, offset: -barW - 3 },
        { val: pending[idx] || 0, color: amber, offset: 0 },
        { val: absent[idx] || 0, color: red, offset: barW + 3 },
      ];
      series.forEach(({ val, color, offset }) => {
        const barH = ((bottom - top) * val) / max;
        const x = centerX + offset - barW / 2;
        const y = bottom - barH;
        ctx.fillStyle = color;
        ctx.beginPath();
        ctx.roundRect ? ctx.roundRect(x, y, barW, barH, [4, 4, 0, 0]) : ctx.rect(x, y, barW, barH);
        ctx.fill();
      });
      ctx.fillStyle = muted; ctx.textAlign = 'center';
      ctx.fillText(label, centerX, height - 8);
    });
  };

  const drawStudentDaily = () => {
    const canvas = document.getElementById('student-daily-chart');
    const empty = document.querySelector('[data-empty="student-daily"]');
    if (!canvas) return;
    const labels = data.daily_labels || [];
    const present = data.daily_present || [];
    const total = data.daily_total || [];
    if (!labels.length) {
      if (empty) empty.style.display = 'block';
      return;
    }
    if (empty) empty.style.display = 'none';
    const ctx = canvas.getContext('2d');
    const width = canvas.clientWidth || 520;
    const height = 220;
    const dpr = window.devicePixelRatio || 1;
    canvas.width = width * dpr; canvas.height = height * dpr; ctx.scale(dpr, dpr);
    const left = 34, right = width - 14, top = 16, bottom = height - 30;
    const max = Math.max(...total, ...present, 1);
    const plotX = (i) => left + ((right - left) * (labels.length === 1 ? 0.5 : i / (labels.length - 1)));
    const plotY = (v) => bottom - ((bottom - top) * v / max);

    ctx.font = '10px system-ui';
    ctx.strokeStyle = grid; ctx.lineWidth = 1;
    for (let step = 0; step <= 3; step += 1) {
      const y = top + ((bottom - top) * step / 3);
      ctx.beginPath(); ctx.moveTo(left, y); ctx.lineTo(right, y); ctx.stroke();
      ctx.fillStyle = muted; ctx.textAlign = 'right';
      ctx.fillText(String(Math.round(max - (max * step / 3))), left - 7, y + 3);
    }

    const drawSeries = (vals, color) => {
      ctx.beginPath();
      vals.forEach((v, i) => { const x = plotX(i), y = plotY(v); i ? ctx.lineTo(x, y) : ctx.moveTo(x, y); });
      ctx.strokeStyle = color; ctx.lineWidth = 2; ctx.stroke();
      vals.forEach((v, i) => { ctx.beginPath(); ctx.fillStyle = color; ctx.arc(plotX(i), plotY(v), 3.5, 0, Math.PI * 2); ctx.fill(); });
    };
    drawSeries(total, slate);
    drawSeries(present, teal);
    ctx.fillStyle = muted; ctx.textAlign = 'center';
    labels.forEach((lbl, i) => ctx.fillText(lbl, plotX(i), height - 8));
  };

  drawLectureBars();
  drawStudentDaily();
  window.addEventListener('resize', () => { drawLectureBars(); drawStudentDaily(); });

  const distribution = document.getElementById('distribution-chart');
  if (distribution) {
    const ctx = distribution.getContext('2d');
    const dpr = window.devicePixelRatio || 1;
    distribution.width = 190 * dpr; distribution.height = 190 * dpr; ctx.scale(dpr, dpr);
    const present = Number(data.today_present || 0);
    const pending = Number(data.today_pending || 0);
    const absent = Number(data.today_absent || 0);
    const total = present + pending + absent;
    const center = 95, radius = 71;
    ctx.lineWidth = 16; ctx.lineCap = 'round'; ctx.beginPath(); ctx.strokeStyle = 'rgba(157,188,218,.10)'; ctx.arc(center, center, radius, 0, Math.PI * 2); ctx.stroke();
    if (total) {
      let startAngle = -Math.PI / 2;
      if (present > 0) {
        const angle = Math.PI * 2 * present / total;
        ctx.beginPath(); ctx.strokeStyle = teal; ctx.arc(center, center, radius, startAngle, startAngle + angle); ctx.stroke();
        startAngle += angle;
      }
      if (pending > 0) {
        const angle = Math.PI * 2 * pending / total;
        ctx.beginPath(); ctx.strokeStyle = '#f5b86f'; ctx.arc(center, center, radius, startAngle, startAngle + angle); ctx.stroke();
      }
    }
  }
});
