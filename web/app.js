/* Lecture-to-Notes Studio Frontend Controller */
const state = {
  config: null,
  lessons: [],
  activeLessonPath: null,
  activeDetail: null,
  activeTab: 'pipeline',
  sse: null,
  framesCache: [],
  roiVideo: null, // { path, width, height, duration, preview_url }
  roiDrag: null,
  fsBrowser: { mode: 'dir', current: '', selected: '', onSelect: null },
  lightboxItem: null,
  buaaStatus: null,
  buaaCatalog: null,
  pushedStreams: [],
  queueItems: [],
  selectedSessions: new Map(), // key -> { subject, week, session, date, title, lesson_path, source, stream_id }
  expandedCourses: new Set(),
  queuePollTimer: null,
};

const $ = (id) => document.getElementById(id);

/* -------------------- Helpers -------------------- */

async function api(url, options = {}) {
  const res = await fetch(url, {
    headers: { 'Content-Type': 'application/json', ...(options.headers || {}) },
    ...options,
  });
  const data = await res.json().catch(() => ({ ok: false, error: `HTTP ${res.status}` }));
  if (!res.ok || data.ok === false) {
    throw new Error(data.error || `请求失败 (${res.status})`);
  }
  return data;
}

function toast(message, kind = 'ok') {
  const el = document.createElement('div');
  el.className = `toast toast-${kind}`;
  el.textContent = message;
  $('toastStack').appendChild(el);
  setTimeout(() => el.remove(), 3800);
}

function escapeHtml(str) {
  return String(str ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function fmtBytes(bytes) {
  if (!bytes) return '0 B';
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let v = bytes, i = 0;
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
  return `${v.toFixed(i >= 2 ? 1 : 0)} ${units[i]}`;
}

function fmtDuration(sec) {
  if (!sec && sec !== 0) return '--';
  const s = Math.max(0, Math.round(sec));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const r = s % 60;
  return h > 0 ? `${h}h ${String(m).padStart(2, '0')}m ${String(r).padStart(2, '0')}s` : `${m}m ${String(r).padStart(2, '0')}s`;
}

function statusLabel(st) {
  const map = {
    completed: '已完成',
    running: '运行中',
    partial: '断点保留',
    pending: '待运行',
    optional: '可选跳过',
    failed: '失败',
    paused: '已暂停',
    waiting_input: '等待导入视频',
    in_progress: '进行中',
  };
  return map[st] || st || '--';
}

function lessonFileUrl(lessonPath, relPath) {
  const encodedLesson = encodeURIComponent(lessonPath);
  const encodedRel = relPath.split('/').map(encodeURIComponent).join('/');
  return `/lesson-files/${encodedLesson}/${encodedRel}`;
}

/* -------------------- View Switching -------------------- */

function showView(name) {
  document.querySelectorAll('.view').forEach((v) => v.classList.remove('active'));
  document.querySelectorAll('.nav-btn').forEach((b) => b.classList.remove('active'));
  if (name === 'welcome') $('viewWelcome').classList.add('active');
  if (name === 'lesson') $('viewLesson').classList.add('active');
  if (name === 'catalog') {
    $('viewCatalog').classList.add('active');
    loadBuaaHub();
  }
  if (name === 'doctor') {
    $('viewDoctor').classList.add('active');
    $('navDoctor').classList.add('active');
    loadDoctor();
  }
  if (name === 'settings') {
    $('viewSettings').classList.add('active');
    $('navSettings').classList.add('active');
    loadConfig();
    loadCodexModels();
  }
}

function switchLessonTab(tabName) {
  state.activeTab = tabName;
  document.querySelectorAll('.tab-btn').forEach((b) => b.classList.toggle('active', b.dataset.tab === tabName));
  document.querySelectorAll('.tab-panel').forEach((p) => p.classList.toggle('active', p.id === `tab-${tabName}`));
  if (tabName === 'inspect' && state.activeLessonPath) loadFramesGallery();
  if (tabName === 'reader' && state.activeDetail) renderReaderArtifacts(state.activeDetail);
}

/* -------------------- Config & Sidebar -------------------- */

async function loadConfig() {
  try {
    const res = await api('/api/config');
    state.config = res.data;
    $('sidebarOutputsPath').textContent = res.data.outputs_dir;
    $('sidebarOutputsPath').title = res.data.outputs_dir;
    $('sidebarDiskInfo').textContent = `可用空间 ${res.data.disk.free_gb} GB / 共 ${res.data.disk.total_gb} GB`;

    // Populate Settings view
    $('cfgOutputsDir').value = res.data.outputs_dir;
    $('cfgDefaultLesson').value = res.data.default_lesson || '';
    $('cfgDiskReadout').textContent = `目标磁盘可用空间：${res.data.disk.free_gb} GB（总容量 ${res.data.disk.total_gb} GB）`;

    // Codex CLI settings
    const ag = res.data.agent || {};
    $('cfgCodexModel').value = ag.model ?? '';
    $('cfgCodexEffort').value = ag.reasoning_effort ?? '';
    $('cfgCodexSandbox').value = ag.sandbox || 'workspace-write';
    $('cfgCodexBin').value = ag.codex_bin || '';
    $('cfgCodexProfile').value = ag.profile || '';
    $('cfgCodexExtraArgs').value = Array.isArray(ag.extra_args) ? ag.extra_args.join(' ') : (ag.extra_args || '');
    $('cfgStrictModelCache').checked = Boolean(ag.strict_model_cache);
    updateCodexCommandPreview();

    // ASR & Runtime settings
    const asr = res.data.asr || {};
    $('cfgAsrBackend').value = asr.backend || 'auto';
    $('cfgAsrDevice').value = asr.device || 'auto';
    $('cfgAsrCompute').value = asr.compute_type || 'auto';
    $('cfgAsrWinModel').value = asr.windows_model || 'large-v3-turbo';
    $('cfgAsrMacModel').value = asr.model || 'whisper-large-v3-turbo-4bit';
    $('cfgAsrLang').value = asr.language || 'zh';
    $('cfgModelCache').value = res.data.runtime?.model_cache || '';
    $('cfgRuntimePython').value = res.data.runtime?.python || '';

    // Frames & Retention
    $('cfgSampleSeconds').value = res.data.frames?.sample_seconds ?? 25;
    $('cfgChunkSeconds').value = asr.chunk_seconds ?? 300;
    $('cfgDeleteMedia').checked = res.data.retention?.delete_media_after_verified_report !== false;

    const roots = res.data.extra_roots || [];
    $('cfgRootsList').innerHTML = roots.map((r) => `
      <div class="root-row">
        <code>${escapeHtml(r)}</code>
        <button class="btn-inline" onclick="revealPath('${encodeURIComponent(r)}')">打开所在文件夹</button>
      </div>
    `).join('') || '<div class="empty-hint">暂无目录</div>';
  } catch (err) {
    toast(err.message, 'error');
  }
}

function updateCodexCommandPreview() {
  const bin = ($('cfgCodexBin')?.value || '').trim() || 'codex';
  const sandbox = $('cfgCodexSandbox')?.value || 'workspace-write';
  const profile = ($('cfgCodexProfile')?.value || '').trim();
  const model = ($('cfgCodexModel')?.value || '').trim();
  const effort = ($('cfgCodexEffort')?.value || '').trim();
  const extra = ($('cfgCodexExtraArgs')?.value || '').trim();
  const parts = [bin, '-a never exec', `--sandbox ${sandbox}`, '--skip-git-repo-check --ephemeral'];
  if (profile) parts.push(`-p ${profile}`);
  if (model) parts.push(`--model ${model}`);
  if (effort) parts.push(`-c model_reasoning_effort="${effort}"`);
  if (extra) parts.push(extra);
  parts.push('--json -- -');
  if ($('codexCmdPreview')) $('codexCmdPreview').textContent = parts.join(' ');
}

async function loadCodexModels() {
  const banner = $('codexStatusBanner');
  try {
    const res = await api('/api/codex/models');
    const d = res.data;
    const dl = $('codexModelOptions');
    dl.innerHTML = (d.models || []).map((m) =>
      `<option value="${escapeHtml(m.slug)}">${escapeHtml(m.display_name)}${m.from_cache ? ' [本机已发现]' : ' [预设]'}</option>`
    ).join('');

    if (d.codex_bin) {
      banner.className = 'codex-status-banner ok';
      const defInfo = d.user_config_defaults?.model ? ` · 全局默认：${d.user_config_defaults.model}` : '';
      const cacheInfo = d.cache_found ? `已从本机读取 ${d.models.filter((m) => m.from_cache).length} 个可用模型` : '未读取到 models_cache.json（可自由填写任意模型名）';
      banner.innerHTML = `<span>✓ Codex CLI 就绪：<code>${escapeHtml(d.codex_bin)}</code> (${escapeHtml(d.version || 'OK')})${escapeHtml(defInfo)}</span><span>${escapeHtml(cacheInfo)}</span>`;
    } else {
      banner.className = 'codex-status-banner warn';
      banner.textContent = '⚠ 未在 PATH 中检测到 codex CLI，请安装 @openai/codex 或在下方手动指定可执行文件路径。';
    }
    updateCodexCommandPreview();
  } catch (err) {
    banner.className = 'codex-status-banner warn';
    banner.textContent = `Codex 检测异常：${err.message}`;
  }
}

async function saveAllGlobalSettings() {
  try {
    await api('/api/config', {
      method: 'POST',
      body: JSON.stringify({
        outputs_dir: $('cfgOutputsDir').value.trim(),
        default_lesson: $('cfgDefaultLesson').value.trim(),
        agent: {
          codex_bin: $('cfgCodexBin').value.trim(),
          model: $('cfgCodexModel').value.trim(),
          reasoning_effort: $('cfgCodexEffort').value.trim(),
          sandbox: $('cfgCodexSandbox').value,
          profile: $('cfgCodexProfile').value.trim(),
          strict_model_cache: $('cfgStrictModelCache').checked,
          extra_args: $('cfgCodexExtraArgs').value.trim(),
        },
        asr: {
          backend: $('cfgAsrBackend').value,
          device: $('cfgAsrDevice').value,
          compute_type: $('cfgAsrCompute').value,
          windows_model: $('cfgAsrWinModel').value.trim(),
          model: $('cfgAsrMacModel').value.trim(),
          language: $('cfgAsrLang').value.trim() || 'zh',
          chunk_seconds: parseInt($('cfgChunkSeconds').value || '300', 10),
        },
        runtime: {
          model_cache: $('cfgModelCache').value.trim(),
          python: $('cfgRuntimePython').value.trim(),
        },
        sample_seconds: parseInt($('cfgSampleSeconds').value || '25', 10),
        delete_media_after_verified_report: $('cfgDeleteMedia').checked,
      }),
    });
    toast('全局配置已保存，并已同步更新 .codex/config.toml！', 'ok');
    await loadConfig();
    await loadCodexModels();
    await loadLessons(false);
    loadDoctor();
  } catch (err) {
    toast(err.message, 'error');
  }
}

async function loadLessons(autoSelectFirst = false) {
  try {
    const res = await api('/api/lessons');
    state.lessons = res.data || [];
    $('lessonCount').textContent = state.lessons.length;
    renderLessonSidebar();
    if (autoSelectFirst && state.lessons.length && !state.activeLessonPath) {
      selectLesson(state.lessons[0].path);
    } else if (!state.lessons.length && !state.activeLessonPath) {
      showView('welcome');
    }
  } catch (err) {
    toast(err.message, 'error');
  }
}

function renderLessonSidebar() {
  const q = ($('lessonSearch').value || '').trim().toLowerCase();
  const filtered = state.lessons.filter((item) => {
    if (!q) return true;
    return `${item.subject} ${item.core_content} ${item.name}`.toLowerCase().includes(q);
  });
  const container = $('lessonList');
  if (!filtered.length) {
    container.innerHTML = '<div class="empty-hint">未找到课程，点击上方「新建课程任务」</div>';
    return;
  }
  container.innerHTML = filtered.map((item) => {
    const active = item.path === state.activeLessonPath ? 'active' : '';
    const stClass = `st-${item.overall_status === 'waiting_input' ? 'pending' : item.overall_status === 'in_progress' ? 'partial' : item.overall_status}`;
    return `
      <div class="lesson-item ${active}" data-path="${escapeHtml(item.path)}">
        <div class="li-top">
          <span class="li-subj">${escapeHtml(item.subject)} · 第${item.week}周(${item.session})</span>
          <span class="status-badge ${stClass}">${statusLabel(item.overall_status)}</span>
        </div>
        <div class="li-title">${escapeHtml(item.core_content || item.name)}</div>
        <div class="li-bar">
          <div class="progress-track"><div class="progress-fill ${item.overall_status === 'running' ? 'fill-running' : ''}" style="width:${item.overall_progress}%"></div></div>
          <span class="li-pct">${item.overall_progress}%</span>
        </div>
      </div>
    `;
  }).join('');

  container.querySelectorAll('.lesson-item').forEach((el) => {
    el.addEventListener('click', () => selectLesson(el.dataset.path));
  });
}

/* -------------------- Lesson Selection & Real-Time SSE -------------------- */

function closeSse() {
  if (state.sse) {
    state.sse.close();
    state.sse = null;
  }
}

async function selectLesson(path) {
  closeSse();
  state.activeLessonPath = path;
  state.roiVideo = null;
  resetRoiCanvasPlaceholder();
  showView('lesson');
  renderLessonSidebar();

  try {
    const res = await api(`/api/lesson/detail?path=${encodeURIComponent(path)}`);
    applyLessonDetail(res.data);
  } catch (err) {
    toast(err.message, 'error');
    return;
  }

  // Open SSE live stream for real-time progress bar & log updates
  const es = new EventSource(`/api/lesson/stream?path=${encodeURIComponent(path)}`);
  es.addEventListener('update', (ev) => {
    try {
      const detail = JSON.parse(ev.data);
      applyLessonDetail(detail);
      syncSidebarItem(detail);
    } catch (_) {}
  });
  es.onerror = () => {
    $('connDot').className = 'dot dot-off';
  };
  es.onopen = () => {
    $('connDot').className = 'dot dot-ok';
  };
  state.sse = es;
}

function syncSidebarItem(detail) {
  const idx = state.lessons.findIndex((x) => x.path === detail.path);
  if (idx >= 0) {
    state.lessons[idx] = {
      ...state.lessons[idx],
      overall_status: detail.overall_status,
      overall_progress: detail.overall_progress,
      frozen: detail.frozen,
      media_cleaned: detail.media_cleaned,
    };
    renderLessonSidebar();
  }
}

function applyLessonDetail(d) {
  const prevPath = state.activeDetail?.path;
  state.activeDetail = d;

  // Header
  $('lhSubject').textContent = d.subject;
  $('lhWeek').textContent = `第 ${d.week} 周 · 第 ${d.session} 次课`;
  $('lhDate').textContent = d.recorded_date || '未设日期';
  $('lhTitle').textContent = d.core_content || d.name;
  $('lhPath').textContent = d.path;

  const statusChip = $('lhStatus');
  statusChip.textContent = statusLabel(d.overall_status);
  statusChip.className = `chip status-badge st-${d.overall_status === 'waiting_input' ? 'pending' : d.overall_status === 'in_progress' ? 'partial' : d.overall_status}`;

  $('lhFrozen').classList.toggle('hidden', !d.frozen);
  $('lhCleaned').classList.toggle('hidden', !d.media_cleaned);

  const isRunning = Boolean(d.active_job);
  $('btnRunPipeline').classList.toggle('hidden', isRunning);
  $('btnStopPipeline').classList.toggle('hidden', !isRunning);
  $('liveRunningPill').classList.toggle('hidden', !isRunning);

  // Error banner
  const errEl = $('lessonErrorBanner');
  if (d.pipeline_error || (d.active_job && d.active_job.attention)) {
    errEl.textContent = `⚠ ${d.pipeline_error || d.active_job.attention}`;
    errEl.classList.remove('hidden');
  } else {
    errEl.classList.add('hidden');
  }

  // Hero progress bars
  $('overallPct').textContent = `${d.overall_progress}%`;
  const runningStage = d.stages.find((s) => s.status === 'running');
  $('overallStageText').textContent = runningStage ? `${runningStage.name} · ${runningStage.detail}` : (d.current_stage_text || statusLabel(d.overall_status));
  $('lessonNote').textContent = d.note || '就绪';

  $('kpiLocalPct').textContent = `${d.local_progress}%`;
  $('kpiSemanticPct').textContent = `${d.semantic_progress}%`;
  $('kpiAsr').textContent = `${d.stats.asr_done_chunks}/${d.stats.asr_total_chunks}`;
  $('kpiFrames').textContent = `${d.stats.frames} / ${d.stats.ocr_lines}`;
  $('kpiElapsed').textContent = d.active_job ? fmtDuration(d.active_job.elapsed_seconds) : (d.jobs[0] ? fmtDuration(d.jobs[0].elapsed_seconds) : '--');

  $('overallBarFill').style.width = `${d.overall_progress}%`;
  $('overallBarFill').className = `progress-fill ${isRunning ? 'fill-running' : d.overall_status === 'failed' ? 'fill-failed' : ''}`;
  $('overallBarNum').textContent = `${d.overall_progress}%`;
  $('localBarFill').style.width = `${d.local_progress}%`;
  $('localBarNum').textContent = `${d.local_progress}%`;
  $('semanticBarFill').style.width = `${d.semantic_progress}%`;
  $('semanticBarNum').textContent = `${d.semantic_progress}%`;

  // Render DAG & Flow Table
  renderPipelineDag(d.stages);
  renderFlowTable(d.stages);
  renderAsrChunks(d.asr_chunks, d.stats);

  // Live Log (only auto-update if watching default worker log)
  if ($('logSourceSelect').value === 'worker') {
    const consoleEl = $('liveLogConsole');
    const atBottom = consoleEl.scrollHeight - consoleEl.scrollTop - consoleEl.clientHeight < 60;
    consoleEl.textContent = d.live_log || '暂无运行日志。点击右上角「一键接续运行」或导入视频后，此处将实时输出进度。';
    if (atBottom) consoleEl.scrollTop = consoleEl.scrollHeight;
  }

  // Setup tab values (update on lesson switch so we don't clobber user typing)
  $('videoReadyChip').textContent = d.video_exists ? '原视频已登记' : (d.media_cleaned ? '已清理归档' : '尚未登记');
  $('videoReadyChip').className = `chip ${d.video_exists || d.media_cleaned ? 'st-completed' : 'st-pending'}`;
  if (prevPath !== d.path) {
    const [x0, y0, x1, y1] = d.roi || [0, 0, 1920, 1080];
    $('roiX0').value = x0;
    $('roiY0').value = y0;
    $('roiX1').value = x1;
    $('roiY1').value = y1;
    $('roiSampleSeconds').value = d.sample_seconds || 25;
    updateRoiReadout();
    $('setupVideoSource').value = d.video_path || '';
  }

  // Configured docs list
  const docs = d.documents || [];
  $('configuredDocsList').innerHTML = docs.map((doc) => `
    <div class="doc-pill">
      <strong>${escapeHtml(doc.title || doc.id)}</strong> (<code>${escapeHtml(doc.id)}</code>) ·
      选页：${escapeHtml(JSON.stringify(doc.pdf_page_ranges || []))}
      ${doc.visual_pages?.length ? `· 页面图：${escapeHtml(doc.visual_pages.join(', '))}` : ''}
    </div>
  `).join('');

  // Quality gates & uncertainties
  renderQualityPanel(d.quality);

  // Reader tab artifacts
  if (state.activeTab === 'reader' || prevPath !== d.path) {
    renderReaderArtifacts(d);
  }
}

function renderPipelineDag(stages) {
  const byId = Object.fromEntries(stages.map((s) => [s.id, s]));
  const nodeHtml = (id) => {
    const s = byId[id];
    if (!s) return '';
    return `
      <div class="dag-node node-${s.status}" title="${escapeHtml(s.detail)}">
        <div class="dn-top">
          <span class="compute-badge compute-${s.compute}">${s.compute === 'codex' ? 'Codex' : '本地'}</span>
          <span class="status-badge st-${s.status}" style="padding:1px 6px;font-size:10.5px">${statusLabel(s.status)}</span>
        </div>
        <div class="dn-name">${s.order}. ${escapeHtml(s.name)}</div>
        <div class="dn-engine">${escapeHtml(s.engine)}</div>
        <div class="dn-mini-bar"><i style="width:${s.progress}%"></i></div>
      </div>
    `;
  };

  $('pipelineDag').innerHTML = `
    <div class="dag-col">${nodeHtml('source')}</div>
    <div class="dag-arrow">→</div>
    <div class="dag-col">
      <div class="dag-track">
        <span class="dag-track-label">语音轨</span>
        ${nodeHtml('audio')}<span class="dag-inline-arrow">→</span>${nodeHtml('vad')}<span class="dag-inline-arrow">→</span>${nodeHtml('asr')}
      </div>
      <div class="dag-track">
        <span class="dag-track-label">板书轨</span>
        ${nodeHtml('frames')}<span class="dag-inline-arrow">→</span>${nodeHtml('ocr')}
      </div>
      <div class="dag-track">
        <span class="dag-track-label">教材轨</span>
        ${nodeHtml('documents')}
      </div>
    </div>
    <div class="dag-arrow">→</div>
    <div class="dag-col">
      <div class="dag-track">
        <span class="dag-track-label">语义交付</span>
        ${nodeHtml('board_review')}<span class="dag-inline-arrow">→</span>${nodeHtml('record')}<span class="dag-inline-arrow">→</span>${nodeHtml('report')}<span class="dag-inline-arrow">→</span>${nodeHtml('verify_freeze')}
      </div>
    </div>
  `;
}

function renderFlowTable(stages) {
  $('flowTableBody').innerHTML = stages.map((s) => {
    const fillCls = s.status === 'running' ? 'fill-running' : s.status === 'failed' ? 'fill-failed' : (s.compute === 'codex' ? 'fill-codex' : 'fill-local');
    return `
      <tr class="${s.status === 'running' ? 'row-running' : ''}">
        <td class="td-order">${String(s.order).padStart(2, '0')}</td>
        <td class="td-name">${escapeHtml(s.name)}</td>
        <td><code>${escapeHtml(s.engine)}</code></td>
        <td><span class="compute-badge compute-${s.compute}">${s.compute === 'codex' ? 'Codex 额度' : '本地零Token'}</span></td>
        <td>
          <div class="td-prog">
            <div class="progress-track"><div class="progress-fill ${fillCls}" style="width:${s.progress}%"></div></div>
            <span>${Math.round(s.progress)}%</span>
          </div>
        </td>
        <td><span class="status-badge st-${s.status}">${statusLabel(s.status)}</span></td>
        <td>${escapeHtml(s.detail)}</td>
      </tr>
    `;
  }).join('');
}

function renderAsrChunks(chunks, stats) {
  $('asrSummaryChip').textContent = `${stats.asr_done_chunks} / ${stats.asr_total_chunks} 块`;
  const grid = $('asrChunkGrid');
  if (!chunks || !chunks.length) {
    grid.innerHTML = '<div class="empty-hint">音轨抽取完成后将展示全课 5 分钟 ASR 分块进度网格</div>';
    return;
  }
  grid.innerHTML = chunks.map((c) => {
    const cls = c.done ? 'done' : (c.running ? 'running' : '');
    const sub = c.done ? `${c.segments} 句` : (c.running ? '转写中' : '待转写');
    return `<div class="chunk-cell ${cls}" title="分块 #${c.index + 1} (${c.label}) · ${sub}"><strong>#${c.index + 1} ${c.label}</strong><span>${sub}</span></div>`;
  }).join('');
}

function renderQualityPanel(q) {
  const items = [
    ['板书核对门禁', q.board_gate || 'pending'],
    ['Record 编修门禁', q.record_gate || 'pending'],
    ['讲解报告门禁', q.report_gate || 'pending'],
    ['本地链接与公式校验', q.checks_passed === true ? 'completed' : (q.checks_passed === false ? 'failed' : 'pending')],
  ];
  $('qualityGatesGrid').innerHTML = items.map(([label, st]) => `
    <div class="gate-card">
      <strong>${label}</strong>
      <span class="status-badge st-${st}">${statusLabel(st)}</span>
    </div>
  `).join('');

  const errBox = $('qualityErrorsBox');
  if (q.check_errors && q.check_errors.length) {
    errBox.className = 'alert alert-danger';
    errBox.style.marginTop = '12px';
    errBox.innerHTML = `<strong>校验发现 ${q.check_errors.length} 项错误：</strong><br>` + q.check_errors.slice(0, 10).map(escapeHtml).join('<br>');
  } else {
    errBox.className = 'hidden';
  }

  const uncs = q.uncertainties || [];
  $('uncertaintiesCount').textContent = `${uncs.length} 条`;
  $('uncertaintiesList').innerHTML = uncs.length
    ? uncs.map((u) => `<div class="unc-item">${escapeHtml(u)}</div>`).join('')
    : '<div class="empty-hint">当前无存疑记录</div>';
}

/* -------------------- Visual ROI Canvas -------------------- */

function resetRoiCanvasPlaceholder() {
  $('roiPlaceholder').classList.remove('hidden');
  $('roiImage').classList.add('hidden');
  $('roiCanvas').classList.add('hidden');
  $('roiScrubberBar').classList.add('hidden');
}

function getRoiInputs() {
  return [
    parseInt($('roiX0').value || '0', 10),
    parseInt($('roiY0').value || '0', 10),
    parseInt($('roiX1').value || '1920', 10),
    parseInt($('roiY1').value || '1080', 10),
  ];
}

function setRoiInputs([x0, y0, x1, y1]) {
  $('roiX0').value = Math.round(x0);
  $('roiY0').value = Math.round(y0);
  $('roiX1').value = Math.round(x1);
  $('roiY1').value = Math.round(y1);
  updateRoiReadout();
  drawRoiOverlay();
}

function updateRoiReadout() {
  const [x0, y0, x1, y1] = getRoiInputs();
  const w = Math.max(0, x1 - x0);
  const h = Math.max(0, y1 - y0);
  $('roiSizeReadout').textContent = `选区尺寸：${w} × ${h} px  ([${x0}, ${y0}] → [${x1}, ${y1}])`;
}

function drawRoiOverlay() {
  const canvas = $('roiCanvas');
  const img = $('roiImage');
  if (!state.roiVideo || img.classList.contains('hidden')) return;
  const rect = img.getBoundingClientRect();
  if (!rect.width || !rect.height) return;
  canvas.width = rect.width;
  canvas.height = rect.height;

  const ctx = canvas.getContext('2d');
  ctx.clearRect(0, 0, canvas.width, canvas.height);

  const [x0, y0, x1, y1] = getRoiInputs();
  const sx = canvas.width / state.roiVideo.width;
  const sy = canvas.height / state.roiVideo.height;
  const rx = x0 * sx, ry = y0 * sy, rw = (x1 - x0) * sx, rh = (y1 - y0) * sy;

  // Dim outside region
  ctx.fillStyle = 'rgba(0, 0, 0, 0.45)';
  ctx.fillRect(0, 0, canvas.width, canvas.height);
  ctx.clearRect(rx, ry, rw, rh);

  // Crisp highlight rectangle
  ctx.strokeStyle = '#2dd4bf';
  ctx.lineWidth = 2.5;
  ctx.strokeRect(rx, ry, rw, rh);

  // Label badge
  const tag = `ROI ${Math.max(0, x1 - x0)}×${Math.max(0, y1 - y0)}`;
  ctx.font = '600 12px -apple-system, sans-serif';
  const tw = ctx.measureText(tag).width + 12;
  ctx.fillStyle = '#12665b';
  ctx.fillRect(rx, Math.max(0, ry - 22), tw, 20);
  ctx.fillStyle = '#ffffff';
  ctx.fillText(tag, rx + 6, Math.max(14, ry - 8));
}

async function loadVideoPreview(videoPath, timestamp = null) {
  if (!videoPath) {
    toast('请先提供本地视频文件路径', 'error');
    return;
  }
  try {
    toast('正在用 FFmpeg 抽取预览帧...', 'ok');
    const payload = { path: videoPath };
    if (timestamp !== null) payload.timestamp = timestamp;
    const res = await api('/api/video/probe', { method: 'POST', body: JSON.stringify(payload) });
    state.roiVideo = res.data;
    const img = $('roiImage');
    img.onload = () => {
      $('roiPlaceholder').classList.add('hidden');
      img.classList.remove('hidden');
      $('roiCanvas').classList.remove('hidden');
      $('roiScrubberBar').classList.remove('hidden');
      $('roiTimestampInput').value = Math.round(res.data.timestamp);
      $('roiVideoDimLabel').textContent = `${res.data.width}×${res.data.height} · ${fmtDuration(res.data.duration)}`;
      // Clamp current ROI inside video dimensions
      const [x0, y0, x1, y1] = getRoiInputs();
      if (x1 > res.data.width || y1 > res.data.height || x1 <= x0 || y1 <= y0) {
        setRoiInputs([0, 0, res.data.width, res.data.height]);
      } else {
        drawRoiOverlay();
      }
    };
    img.src = res.data.preview_url;
  } catch (err) {
    toast(err.message, 'error');
  }
}

function initRoiCanvasEvents() {
  const canvas = $('roiCanvas');
  const toVideoCoords = (ev) => {
    const rect = canvas.getBoundingClientRect();
    const cx = Math.max(0, Math.min(rect.width, ev.clientX - rect.left));
    const cy = Math.max(0, Math.min(rect.height, ev.clientY - rect.top));
    return [
      Math.round((cx / rect.width) * state.roiVideo.width),
      Math.round((cy / rect.height) * state.roiVideo.height),
    ];
  };

  canvas.addEventListener('mousedown', (ev) => {
    if (!state.roiVideo) return;
    const [vx, vy] = toVideoCoords(ev);
    state.roiDrag = { startX: vx, startY: vy };
  });

  window.addEventListener('mousemove', (ev) => {
    if (!state.roiDrag || !state.roiVideo) return;
    const [vx, vy] = toVideoCoords(ev);
    const x0 = Math.min(state.roiDrag.startX, vx);
    const y0 = Math.min(state.roiDrag.startY, vy);
    const x1 = Math.max(state.roiDrag.startX, vx);
    const y1 = Math.max(state.roiDrag.startY, vy);
    if (x1 - x0 > 10 && y1 - y0 > 10) {
      setRoiInputs([x0, y0, x1, y1]);
    }
  });

  window.addEventListener('mouseup', () => {
    state.roiDrag = null;
  });

  ['roiX0', 'roiY0', 'roiX1', 'roiY1'].forEach((id) => {
    $(id).addEventListener('input', () => {
      updateRoiReadout();
      drawRoiOverlay();
    });
  });

  window.addEventListener('resize', drawRoiOverlay);
}

/* -------------------- Frames Gallery & Lightbox -------------------- */

async function loadFramesGallery() {
  if (!state.activeLessonPath) return;
  try {
    const res = await api(`/api/lesson/frames?path=${encodeURIComponent(state.activeLessonPath)}&limit=300`);
    state.framesCache = res.data.items || [];
    renderFramesGallery();
  } catch (err) {
    toast(err.message, 'error');
  }
}

function renderFramesGallery() {
  const q = ($('frameSearchInput').value || '').trim().toLowerCase();
  const list = state.framesCache.filter((f) => !q || `${f.timestamp} ${f.ocr}`.toLowerCase().includes(q));
  const el = $('framesGallery');
  if (!list.length) {
    el.innerHTML = '<div class="empty-hint">暂无板书抽帧图像（完成抽帧阶段后将自动展示）</div>';
    return;
  }
  el.innerHTML = list.map((f, i) => `
    <div class="frame-card" data-idx="${i}">
      <img loading="lazy" src="${lessonFileUrl(state.activeLessonPath, f.board_rel)}" alt="${escapeHtml(f.timestamp)}">
      <div class="frame-card-body">
        <div class="frame-ts">#${f.index} · ${escapeHtml(f.timestamp)}</div>
        <div class="frame-ocr">${escapeHtml(f.ocr || '（暂无 OCR 文本）')}</div>
      </div>
    </div>
  `).join('');

  el.querySelectorAll('.frame-card').forEach((card) => {
    card.addEventListener('click', () => openLightbox(list[Number(card.dataset.idx)]));
  });
}

function openLightbox(item) {
  state.lightboxItem = item;
  $('lbTitle').textContent = `第 ${item.index} 帧 · 视频时间 ${item.timestamp}`;
  $('lbImage').src = lessonFileUrl(state.activeLessonPath, item.board_rel);
  $('lbOcrText').textContent = item.ocr || '（无 OCR 候选文本）';
  $('btnLbBoard').className = 'btn btn-secondary btn-sm';
  $('btnLbFull').className = 'btn btn-ghost btn-sm';
  $('modalLightbox').classList.remove('hidden');
}

/* -------------------- Artifact Reader -------------------- */

function renderReaderArtifacts(detail) {
  const pillsEl = $('artifactPills');
  const stageEl = $('readerStage');
  const openBtn = $('btnOpenArtifactTab');
  const artifacts = detail.artifacts || [];

  if (!artifacts.length) {
    pillsEl.innerHTML = '';
    openBtn.classList.add('hidden');
    stageEl.innerHTML = '<div class="empty-hint">当前课程尚未生成可阅读文档或离线报告。</div>';
    return;
  }

  const currentRel = pillsEl.querySelector('.artifact-pill.active')?.dataset.rel;
  const selected = artifacts.find((a) => a.rel === currentRel) || artifacts[0];

  pillsEl.innerHTML = artifacts.map((a) => `
    <button class="artifact-pill ${a.rel === selected.rel ? 'active' : ''}" data-rel="${escapeHtml(a.rel)}" data-kind="${a.kind}">
      ${escapeHtml(a.label)}
    </button>
  `).join('');

  pillsEl.querySelectorAll('.artifact-pill').forEach((btn) => {
    btn.addEventListener('click', () => {
      pillsEl.querySelectorAll('.artifact-pill').forEach((b) => b.classList.remove('active'));
      btn.classList.add('active');
      loadArtifactPreview(detail.path, btn.dataset.rel, btn.dataset.kind);
    });
  });

  if (stageEl.dataset.loaded !== `${detail.path}::${selected.rel}`) {
    loadArtifactPreview(detail.path, selected.rel, selected.kind);
  }
}

async function loadArtifactPreview(lessonPath, rel, kind) {
  const stageEl = $('readerStage');
  const openBtn = $('btnOpenArtifactTab');
  const url = lessonFileUrl(lessonPath, rel);
  stageEl.dataset.loaded = `${lessonPath}::${rel}`;
  openBtn.href = url;
  openBtn.classList.remove('hidden');

  if (kind === 'html') {
    stageEl.innerHTML = `<iframe class="reader-iframe" src="${url}"></iframe>`;
  } else {
    try {
      const resp = await fetch(url);
      const txt = await resp.text();
      stageEl.innerHTML = `<pre class="reader-text">${escapeHtml(txt.slice(0, 180000))}</pre>`;
    } catch (err) {
      stageEl.innerHTML = `<div class="empty-hint">读取失败：${escapeHtml(err.message)}</div>`;
    }
  }
}

/* -------------------- Environment Doctor -------------------- */

async function loadDoctor() {
  try {
    const res = await api('/api/doctor');
    const d = res.data;
    $('doctorBadge').textContent = `${d.ready_count}/${d.total_count}`;
    $('doctorSummaryBar').innerHTML = `
      <div>
        <div class="eyebrow">主机环境与算力资源</div>
        <h2 style="margin-top:4px">${escapeHtml(d.platform)}</h2>
        <div class="muted-note">模型缓存：<code>${escapeHtml(d.model_cache)}</code> · 默认模型：<code>${escapeHtml(d.agent?.model || '--')} / ${escapeHtml(d.agent?.reasoning_effort || '--')}</code></div>
      </div>
      <div class="kpi-strip">
        <div class="kpi-box"><div class="kpi-label">就绪项</div><div class="kpi-val">${d.ready_count} / ${d.total_count}</div></div>
        <div class="kpi-box"><div class="kpi-label">可用磁盘</div><div class="kpi-val">${d.disk.free_gb} GB</div></div>
      </div>
    `;
    $('doctorChecksGrid').innerHTML = d.checks.map((c) => `
      <div class="doc-check-card">
        <div class="doc-check-icon ${c.ok ? 'ok' : 'fail'}">${c.ok ? '✓' : '!'}</div>
        <div>
          <div class="doc-check-title">${escapeHtml(c.label)}</div>
          <div class="doc-check-detail">${escapeHtml(c.detail)}</div>
        </div>
      </div>
    `).join('');
  } catch (err) {
    toast(err.message, 'error');
  }
}

/* -------------------- Native Finder & Built-in FS Browser -------------------- */

async function pickNative(mode, prompt, onPicked) {
  try {
    const res = await api('/api/fs/pick', { method: 'POST', body: JSON.stringify({ mode, prompt }) });
    if (res.path && onPicked) onPicked(res.path);
  } catch (err) {
    toast(err.message, 'error');
  }
}

async function openFsBrowser({ mode = 'dir', title = '选择本地目录', startPath = '', onSelect }) {
  state.fsBrowser = { mode, current: startPath || state.config?.outputs_dir || '', selected: '', onSelect };
  $('fsModalTitle').textContent = title;
  $('btnFsMkdir').classList.toggle('hidden', mode !== 'dir');
  $('modalFsBrowser').classList.remove('hidden');
  await refreshFsBrowser(state.fsBrowser.current);
}

async function refreshFsBrowser(targetPath) {
  try {
    const res = await api(`/api/fs/browse?path=${encodeURIComponent(targetPath || '')}&mode=${state.fsBrowser.mode}`);
    const d = res.data;
    state.fsBrowser.current = d.current;
    if (state.fsBrowser.mode === 'dir') {
      state.fsBrowser.selected = d.current;
    } else {
      state.fsBrowser.selected = '';
    }

    $('fsCurrentInput').value = d.current;
    $('fsMetaInfo').textContent = `写入权限：${d.writable ? '可写 ✓' : '只读'} · 磁盘剩余 ${d.disk.free_gb} GB`;
    $('fsSelectedHint').textContent = state.fsBrowser.selected || '请选择目标文件';

    $('fsShortcuts').innerHTML = d.shortcuts.map((s) => `
      <button class="btn-chip" data-path="${escapeHtml(s.path)}">${escapeHtml(s.label)}</button>
    `).join('');
    $('fsShortcuts').querySelectorAll('.btn-chip').forEach((b) => {
      b.addEventListener('click', () => refreshFsBrowser(b.dataset.path));
    });

    $('btnFsUp').disabled = !d.parent;
    $('btnFsUp').onclick = () => d.parent && refreshFsBrowser(d.parent);

    const listEl = $('fsEntryList');
    if (!d.entries.length) {
      listEl.innerHTML = '<div class="empty-hint">此目录下没有匹配项</div>';
      return;
    }
    listEl.innerHTML = d.entries.map((entry) => `
      <div class="fs-row" data-path="${escapeHtml(entry.path)}" data-dir="${entry.is_dir ? '1' : '0'}">
        <div class="fs-row-left">
          <span>${entry.is_dir ? '📁' : (state.fsBrowser.mode === 'pdf' ? '📄' : '🎬')}</span>
          <span>${escapeHtml(entry.name)}</span>
        </div>
        <span class="fs-row-size">${entry.is_dir ? '目录' : fmtBytes(entry.size)}</span>
      </div>
    `).join('');

    listEl.querySelectorAll('.fs-row').forEach((row) => {
      row.addEventListener('click', () => {
        const isDir = row.dataset.dir === '1';
        if (isDir) {
          refreshFsBrowser(row.dataset.path);
        } else {
          listEl.querySelectorAll('.fs-row').forEach((r) => r.classList.remove('selected'));
          row.classList.add('selected');
          state.fsBrowser.selected = row.dataset.path;
          $('fsSelectedHint').textContent = row.dataset.path;
        }
      });
    });
  } catch (err) {
    toast(err.message, 'error');
  }
}

window.revealPath = async (encoded) => {
  try {
    await api('/api/fs/reveal', { method: 'POST', body: JSON.stringify({ path: decodeURIComponent(encoded) }) });
  } catch (err) {
    toast(err.message, 'error');
  }
};

/* -------------------- New Lesson Preview Path -------------------- */

function updateNewLessonPreviewPath() {
  const base = ($('nlOutputDir').value || '').trim() || state.config?.outputs_dir || 'outputs';
  const subj = ($('nlSubject').value || '').trim() || '<课程名>';
  const week = String(Math.max(1, parseInt($('nlWeek').value || '1', 10))).padStart(2, '0');
  const sess = Math.max(1, parseInt($('nlSession').value || '1', 10));
  const title = ($('nlTitle').value || '').trim() || '<核心内容>';
  $('nlPreviewPath').textContent = `${base}/${subj}/第${week}周（${sess}）-${title}/`;
}

function openNewLessonModal() {
  $('nlDate').value = new Date().toISOString().slice(0, 10);
  $('nlOutputDir').value = state.config?.outputs_dir || '';
  updateNewLessonPreviewPath();
  $('modalNewLesson').classList.remove('hidden');
}

/* -------------------- BUAA Course Catalog & Download Hub -------------------- */

function buildBrowserGrabberScript() {
  const endpoint = `${window.location.origin}/api/buaa/push-stream`;
  return `(() => {
  const videos = Array.from(document.querySelectorAll('video')).map((v, i) => ({
    index: i,
    src: v.currentSrc || v.getAttribute('src') || '',
    duration: Number.isFinite(v.duration) ? Math.round(v.duration) : null,
    width: v.videoWidth || null,
    height: v.videoHeight || null,
    role: i === 0 ? 'teacher' : 'ppt'
  })).filter(v => v.src && v.src.startsWith('http'));
  if (!videos.length) { alert('当前页面未检测到可直链下载的 HTTP 视频流，请先点击播放视频后再运行。'); return; }
  const rawTitle = (document.querySelector('h1, .course-name, .living-title, title')?.textContent || document.title || '北航课程').trim();
  Promise.all(videos.map(v => fetch('${endpoint}', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      course_name: rawTitle.split(/[-–—|]/)[0].trim() || '北航课程',
      title: rawTitle,
      page_url: location.href,
      media_url: v.src,
      stream_role: v.role,
      duration_seconds: v.duration,
      width: v.width,
      height: v.height
    })
  }))).then(() => alert('已推送 ' + videos.length + ' 路视频流到 Lecture-to-Notes 本地工作台！请切回工作台选择下载与分析。'))
    .catch(err => alert('推送失败，请确认本地工作台已启动：' + err));
})();`;
}

async function loadBuaaHub() {
  try {
    const [stRes, streamRes] = await Promise.all([api('/api/buaa/status'), api('/api/buaa/streams')]);
    state.buaaStatus = stRes.data;
    state.pushedStreams = streamRes.data || [];
    state.queueItems = stRes.data.queue || [];
    renderBuaaStatus();
    renderPushedStreams();
    renderBatchQueue();
    if (stRes.data.logged_in && !state.buaaCatalog) {
      await fetchBuaaCatalog(false);
    }
    startQueuePolling();
  } catch (err) {
    toast(err.message, 'error');
  }
}

function startQueuePolling() {
  if (state.queuePollTimer) clearInterval(state.queuePollTimer);
  state.queuePollTimer = setInterval(async () => {
    if (!$('viewCatalog').classList.contains('active')) return;
    try {
      const [qRes, sRes] = await Promise.all([api('/api/buaa/queue'), api('/api/buaa/streams')]);
      const prevRunning = state.queueItems.some((x) => x.status === 'running' || x.status === 'queued');
      state.queueItems = qRes.data || [];
      state.pushedStreams = sRes.data || [];
      renderBatchQueue();
      renderPushedStreams();
      const nowRunning = state.queueItems.some((x) => x.status === 'running' || x.status === 'queued');
      if (prevRunning && !nowRunning) {
        loadLessons(false);
        if (state.buaaStatus?.logged_in) fetchBuaaCatalog(false);
      }
    } catch (_) {}
  }, 3000);
}

function renderBuaaStatus() {
  const st = state.buaaStatus;
  if (!st) return;
  if (st.logged_in) {
    $('buaaLoginSummary').innerHTML = `<span class="status-badge st-completed">已登录</span> ${escapeHtml(st.real_name || st.student_id)} (${escapeHtml(st.student_id)})`;
    $('buaaLoginHint').textContent = `已接入北航智慧教室，共缓存 ${st.cached_course_count} 门课程。点击右上角「同步我的北航课程」随时刷新。`;
    $('btnBuaaAutoLogin').classList.add('hidden');
  } else if (st.has_saved_credentials) {
    $('buaaLoginSummary').textContent = `检测到本地已保存北航账号：${st.saved_student_id}`;
    $('buaaLoginHint').textContent = '可直接点击「使用已保存账号一键同步」，或在右侧手动输入其他账号登录。';
    $('btnBuaaAutoLogin').classList.remove('hidden');
  } else {
    $('buaaLoginSummary').textContent = '尚未登录北航统一身份认证';
    $('buaaLoginHint').textContent = '输入学号和密码即可拉取本学期全部课程与课次（凭据仅存内存，不写入日志）。';
    $('btnBuaaAutoLogin').classList.add('hidden');
  }
}

async function fetchBuaaCatalog(force = false) {
  try {
    toast(force ? '正在从北航智慧教室同步本学期全部课程...' : '正在加载课程目录...', 'ok');
    const res = await api(`/api/buaa/catalog?force=${force ? '1' : '0'}`);
    state.buaaCatalog = res.data;
    if (res.data.courses.length && !state.expandedCourses.size) {
      state.expandedCourses.add(res.data.courses[0].course_name);
    }
    renderCatalogCourses();
    toast(`已同步 ${res.data.course_count} 门课程！`, 'ok');
  } catch (err) {
    toast(err.message, 'error');
  }
}

function renderPushedStreams() {
  const el = $('pushedStreamsList');
  if (!state.pushedStreams.length) {
    el.innerHTML = '<div class="empty-hint">暂未收到回放页推送的视频流。点击右上角「复制回放页一键推送代码」，在北航回放页 F12 控制台粘贴回车即可自动捕获教师机位 MP4。</div>';
    return;
  }
  el.innerHTML = state.pushedStreams.map((s) => `
    <div class="stream-card">
      <div class="stream-card-top">
        <span class="chip chip-subject">${s.stream_role === 'teacher' ? '🎥 教师机位流' : '🖥️ PPT/屏幕流'}</span>
        <span class="chip ${s.has_live_url ? 'st-completed' : 'st-failed'}">${s.has_live_url ? '直链有效' : '需重新推送'}</span>
      </div>
      <div class="stream-title">${escapeHtml(s.course_name)} · ${escapeHtml(s.title || s.date)}</div>
      <div class="stream-meta">
        ${s.date || '--'} · ${s.duration_seconds ? fmtDuration(s.duration_seconds) : '时长待测'} ${s.width ? `· ${s.width}×${s.height}` : ''}
      </div>
      <div class="btn-row">
        <button class="btn btn-secondary btn-sm" ${s.has_live_url ? '' : 'disabled'} onclick="enqueueStreamTask('${s.id}', 'download_only')">⬇ 仅下载</button>
        <button class="btn btn-primary btn-sm" ${s.has_live_url ? '' : 'disabled'} onclick="enqueueStreamTask('${s.id}', 'download_and_analyze')">▶ 下载并分析</button>
        <button class="btn btn-ghost btn-sm" onclick="deletePushedStream('${s.id}')">移除</button>
      </div>
    </div>
  `).join('');
}

window.enqueueStreamTask = async (streamId, mode) => {
  const item = state.pushedStreams.find((x) => x.id === streamId);
  if (!item) return;
  const week = parseInt(prompt('确认本节周次（数字）：', '1') || '1', 10) || 1;
  const session = parseInt(prompt('确认当周第几次课（数字）：', '1') || '1', 10) || 1;
  try {
    await api('/api/buaa/queue/enqueue', {
      method: 'POST',
      body: JSON.stringify({
        tasks: [{
          subject: item.course_name,
          week,
          session,
          title: item.title || `${item.date} 课堂`,
          date: item.date || new Date().toISOString().slice(0, 10),
          stream_id: streamId,
          mode,
          output_dir: state.config?.outputs_dir || '',
        }],
      }),
    });
    toast(mode === 'download_and_analyze' ? '已加入「下载并分析」队列！' : '已加入「仅下载」队列！', 'ok');
    const qRes = await api('/api/buaa/queue');
    state.queueItems = qRes.data || [];
    renderBatchQueue();
  } catch (err) {
    toast(err.message, 'error');
  }
};

window.deletePushedStream = async (streamId) => {
  await api('/api/buaa/streams/delete', { method: 'POST', body: JSON.stringify({ id: streamId }) });
  state.pushedStreams = state.pushedStreams.filter((x) => x.id !== streamId);
  renderPushedStreams();
};

function renderBatchQueue() {
  const card = $('batchQueueCard');
  const list = $('batchQueueList');
  if (!state.queueItems.length) {
    card.classList.add('hidden');
    return;
  }
  card.classList.remove('hidden');
  list.innerHTML = state.queueItems.slice().reverse().map((q) => {
    const cls = `q-${q.status}`;
    const stBadge = q.status === 'queued' ? 'st-pending' : `st-${q.status}`;
    return `
      <div class="queue-row ${cls}">
        <div>
          <strong>${escapeHtml(q.subject)}</strong> · 第${String(q.week).padStart(2, '0')}周（${q.session}）- ${escapeHtml(q.title)}
          <span class="chip">${q.mode === 'download_and_analyze' ? '下载 + 全流程分析' : '仅下载视频'}</span>
          <div class="muted-note">${escapeHtml(q.message || '')}</div>
        </div>
        <div class="btn-row">
          <span class="status-badge ${stBadge}">${statusLabel(q.status)}</span>
          ${q.lesson_path ? `<button class="btn btn-secondary btn-sm" onclick="openLessonFromCatalog('${encodeURIComponent(q.lesson_path)}')">查看进度 / 报告</button>` : ''}
        </div>
      </div>
    `;
  }).join('');
}

window.openLessonFromCatalog = (encodedPath) => {
  selectLesson(decodeURIComponent(encodedPath));
};

function updateSelectionCounts() {
  const n = state.selectedSessions.size;
  $('selectedCount1').textContent = n;
  $('selectedCount2').textContent = n;
  $('btnBatchDownloadOnly').disabled = n === 0;
  $('btnBatchDownloadAnalyze').disabled = n === 0;
}

function renderCatalogCourses() {
  const container = $('catalogCoursesContainer');
  const courses = state.buaaCatalog?.courses || [];
  const q = ($('catalogSearchInput').value || '').trim().toLowerCase();
  const filtered = courses.filter((c) => !q || `${c.course_name} ${c.teacher} ${c.classroom}`.toLowerCase().includes(q));
  $('catalogCourseCount').textContent = `${filtered.length} 门课`;

  if (!filtered.length) {
    container.innerHTML = '<div class="empty-hint">暂无匹配的课程记录。请先点击上方「登录并拉取课程」或「使用已保存账号一键同步」。</div>';
    return;
  }

  const streamOptions = state.pushedStreams.filter((s) => s.has_live_url).map((s) =>
    `<option value="stream:${s.id}">[推送流] ${escapeHtml(s.course_name)} (${s.stream_role === 'teacher' ? '教师' : 'PPT'})</option>`
  ).join('');

  container.innerHTML = filtered.map((c) => {
    const expanded = state.expandedCourses.has(c.course_name);
    const rowsHtml = expanded ? `
      <table class="course-sessions-table">
        <thead>
          <tr>
            <th style="width:36px">选</th>
            <th style="width:120px">周次 / 课次</th>
            <th style="width:170px">上课日期与时间</th>
            <th style="width:130px">本地状态</th>
            <th>视频来源（直链 MP4 / 本地文件 / 推送流）</th>
            <th style="width:210px">操作</th>
          </tr>
        </thead>
        <tbody>
          ${c.sessions.map((s) => {
            const key = `${c.course_name}::${s.schedule_id || s.teach_date + '_' + s.inferred_session}`;
            const local = s.local_lesson;
            const checked = state.selectedSessions.has(key) ? 'checked' : '';
            const savedEntry = state.selectedSessions.get(key);
            const curVal = savedEntry?.source || '';
            const timeRange = (s.begin_time || '').slice(11, 16) && (s.end_time || '').slice(11, 16)
              ? `${s.begin_time.slice(11, 16)}-${s.end_time.slice(11, 16)}`
              : '';
            const localBadge = local
              ? `<span class="status-badge st-${local.overall_status === 'waiting_input' ? 'pending' : local.overall_status === 'in_progress' ? 'partial' : local.overall_status}">${statusLabel(local.overall_status)} ${local.overall_progress}%</span>`
              : `<span class="status-badge st-pending">未下载</span>`;
            const encKey = encodeURIComponent(key);
            return `
              <tr>
                <td><input type="checkbox" class="sess-chk" data-key="${escapeHtml(key)}" data-course="${escapeHtml(c.course_name)}" data-week="${s.inferred_week}" data-sess="${s.inferred_session}" data-date="${escapeHtml(s.teach_date)}" data-local="${escapeHtml(local?.path || '')}" ${checked}></td>
                <td><strong>第${String(s.inferred_week).padStart(2, '0')}周（${s.inferred_session}）</strong></td>
                <td><code>${escapeHtml(s.teach_date)}</code> <span class="muted-note">${escapeHtml(timeRange)}</span></td>
                <td>${localBadge}</td>
                <td>
                  <div class="sess-src-wrap">
                    <input type="text" class="sess-src-input" data-src-key="${escapeHtml(key)}" value="${escapeHtml(curVal)}" placeholder="${local ? '已有本地课程目录（可直接续跑或补传视频）' : '粘贴签名MP4直链 或 点击右侧选本地视频'}">
                    ${streamOptions ? `<select class="btn-chip" onchange="applyStreamToSession('${encKey}', this.value)"><option value="">选推送流</option>${streamOptions}</select>` : ''}
                    <button class="btn btn-ghost btn-sm" onclick="pickVideoForSession('${encKey}')">选文件</button>
                  </div>
                </td>
                <td>
                  <div class="btn-row">
                    ${local ? `<button class="btn btn-secondary btn-sm" onclick="openLessonFromCatalog('${encodeURIComponent(local.path)}')">查看进度</button>` : ''}
                    <button class="btn btn-ghost btn-sm" onclick="runSingleSession('${encKey}', 'download_only')">仅下载</button>
                    <button class="btn btn-primary btn-sm" onclick="runSingleSession('${encKey}', 'download_and_analyze')">下载并分析</button>
                  </div>
                </td>
              </tr>
            `;
          }).join('')}
        </tbody>
      </table>
    ` : '';

    return `
      <div class="course-group">
        <div class="course-group-head" data-course-toggle="${escapeHtml(c.course_name)}">
          <div>
            <div class="cg-title">${expanded ? '▾' : '▸'} ${escapeHtml(c.course_name)} <span class="chip">${c.session_count} 次课</span></div>
            <div class="cg-meta">教师：${escapeHtml(c.teacher || '--')} · 教室：${escapeHtml(c.classroom || '--')} · 本地已建课 ${c.local_count} 节（已完成 ${c.completed_count} 节）</div>
          </div>
          <span class="btn-inline">${expanded ? '收起课次' : '展开选择课次 ›'}</span>
        </div>
        ${rowsHtml}
      </div>
    `;
  }).join('');

  container.querySelectorAll('[data-course-toggle]').forEach((el) => {
    el.addEventListener('click', () => {
      const name = el.dataset.courseToggle;
      if (state.expandedCourses.has(name)) state.expandedCourses.delete(name);
      else state.expandedCourses.add(name);
      renderCatalogCourses();
    });
  });

  container.querySelectorAll('.sess-chk').forEach((chk) => {
    chk.addEventListener('change', () => {
      const key = chk.dataset.key;
      const srcInput = container.querySelector(`[data-src-key="${CSS.escape(key)}"]`);
      if (chk.checked) {
        state.selectedSessions.set(key, {
          subject: chk.dataset.course,
          week: parseInt(chk.dataset.week || '1', 10),
          session: parseInt(chk.dataset.sess || '1', 10),
          date: chk.dataset.date || new Date().toISOString().slice(0, 10),
          title: `${chk.dataset.date || '课堂'} 课堂笔记`,
          lesson_path: chk.dataset.local || '',
          source: srcInput ? srcInput.value.trim() : '',
          stream_id: '',
        });
      } else {
        state.selectedSessions.delete(key);
      }
      updateSelectionCounts();
    });
  });

  container.querySelectorAll('.sess-src-input').forEach((inp) => {
    inp.addEventListener('input', () => {
      const key = inp.dataset.srcKey;
      const existing = state.selectedSessions.get(key);
      if (existing) existing.source = inp.value.trim();
    });
  });
}

function getSessionPayloadByKey(key) {
  const container = $('catalogCoursesContainer');
  const chk = container.querySelector(`.sess-chk[data-key="${CSS.escape(key)}"]`);
  const inp = container.querySelector(`.sess-src-input[data-src-key="${CSS.escape(key)}"]`);
  if (!chk) return null;
  const rawSrc = inp ? inp.value.trim() : '';
  const isStream = rawSrc.startsWith('stream:');
  return {
    subject: chk.dataset.course,
    week: parseInt(chk.dataset.week || '1', 10),
    session: parseInt(chk.dataset.sess || '1', 10),
    date: chk.dataset.date || new Date().toISOString().slice(0, 10),
    title: `${chk.dataset.date || '课堂'} 课堂笔记`,
    lesson_path: chk.dataset.local || '',
    source: isStream ? '' : rawSrc,
    stream_id: isStream ? rawSrc.slice(7) : '',
    output_dir: state.config?.outputs_dir || '',
  };
}

window.applyStreamToSession = (encKey, val) => {
  if (!val) return;
  const key = decodeURIComponent(encKey);
  const inp = $('catalogCoursesContainer').querySelector(`.sess-src-input[data-src-key="${CSS.escape(key)}"]`);
  if (inp) {
    inp.value = val;
    const saved = state.selectedSessions.get(key);
    if (saved) { saved.source = ''; saved.stream_id = val.slice(7); }
  }
};

window.pickVideoForSession = (encKey) => {
  const key = decodeURIComponent(encKey);
  pickNative('video', '选择该节课的视频文件', (p) => {
    const inp = $('catalogCoursesContainer').querySelector(`.sess-src-input[data-src-key="${CSS.escape(key)}"]`);
    if (inp) inp.value = p;
    const saved = state.selectedSessions.get(key);
    if (saved) saved.source = p;
  });
};

window.runSingleSession = async (encKey, mode) => {
  const key = decodeURIComponent(encKey);
  const payload = getSessionPayloadByKey(key);
  if (!payload) return;
  if (!payload.lesson_path && !payload.source && !payload.stream_id) {
    toast('请先为该节课填入签名 MP4 链接、选择推送流，或点击「选文件」绑定本地视频', 'error');
    return;
  }
  try {
    await api('/api/buaa/queue/enqueue', { method: 'POST', body: JSON.stringify({ tasks: [{ ...payload, mode }] }) });
    toast(`已加入队列：${payload.subject} 第${payload.week}周（${payload.session}）`, 'ok');
    const qRes = await api('/api/buaa/queue');
    state.queueItems = qRes.data || [];
    renderBatchQueue();
  } catch (err) {
    toast(err.message, 'error');
  }
};

async function runBatchSelected(mode) {
  const tasks = [];
  for (const key of state.selectedSessions.keys()) {
    const payload = getSessionPayloadByKey(key);
    if (payload) tasks.push({ ...payload, mode });
  }
  if (!tasks.length) return;
  const missing = tasks.filter((t) => !t.lesson_path && !t.source && !t.stream_id);
  if (missing.length) {
    toast(`有 ${missing.length} 节已勾选课程尚未绑定视频来源，请先选文件或粘贴直链`, 'error');
    return;
  }
  try {
    await api('/api/buaa/queue/enqueue', { method: 'POST', body: JSON.stringify({ tasks }) });
    toast(`已将 ${tasks.length} 节课程加入顺序执行队列！`, 'ok');
    state.selectedSessions.clear();
    updateSelectionCounts();
    renderCatalogCourses();
    const qRes = await api('/api/buaa/queue');
    state.queueItems = qRes.data || [];
    renderBatchQueue();
  } catch (err) {
    toast(err.message, 'error');
  }
}

/* -------------------- Event Wiring -------------------- */

function bindEvents() {
  // Sidebar navigation
  $('sidebarSaveCard').addEventListener('click', () => showView('settings'));
  $('navCatalog').addEventListener('click', () => showView('catalog'));
  $('welcomeCatalog').addEventListener('click', () => showView('catalog'));
  $('navDoctor').addEventListener('click', () => showView('doctor'));
  $('navSettings').addEventListener('click', () => showView('settings'));
  $('btnNewLesson').addEventListener('click', openNewLessonModal);
  $('welcomeNewLesson').addEventListener('click', openNewLessonModal);
  $('welcomeSetDir').addEventListener('click', () => showView('settings'));
  $('welcomeDoctor').addEventListener('click', () => showView('doctor'));
  $('lessonSearch').addEventListener('input', renderLessonSidebar);

  // Course Catalog Hub events
  $('btnBuaaLogin').addEventListener('click', async () => {
    try {
      toast('正在登录北航统一认证...', 'ok');
      const res = await api('/api/buaa/login', {
        method: 'POST',
        body: JSON.stringify({ student_id: $('buaaSidInput').value.trim(), password: $('buaaPwdInput').value }),
      });
      state.buaaStatus = res.data;
      renderBuaaStatus();
      await fetchBuaaCatalog(true);
    } catch (err) {
      toast(err.message, 'error');
    }
  });
  $('btnBuaaAutoLogin').addEventListener('click', async () => {
    try {
      toast('正在使用本地保存账号登录并同步课表...', 'ok');
      const res = await api('/api/buaa/login', { method: 'POST', body: JSON.stringify({}) });
      state.buaaStatus = res.data;
      renderBuaaStatus();
      await fetchBuaaCatalog(true);
    } catch (err) {
      toast(err.message, 'error');
    }
  });
  $('btnSyncBuaaCatalog').addEventListener('click', () => fetchBuaaCatalog(true));
  $('btnCopyGrabber').addEventListener('click', () => {
    navigator.clipboard.writeText(buildBrowserGrabberScript());
    toast('已复制一键推送代码！去北航回放页按 F12 打开控制台粘贴回车即可', 'ok');
  });
  $('btnRefreshStreams').addEventListener('click', async () => {
    const res = await api('/api/buaa/streams');
    state.pushedStreams = res.data || [];
    renderPushedStreams();
    renderCatalogCourses();
  });
  $('btnClearQueue').addEventListener('click', async () => {
    const res = await api('/api/buaa/queue/clear', { method: 'POST', body: JSON.stringify({}) });
    state.queueItems = res.data || [];
    renderBatchQueue();
  });
  $('catalogSearchInput').addEventListener('input', renderCatalogCourses);
  $('btnBatchDownloadOnly').addEventListener('click', () => runBatchSelected('download_only'));
  $('btnBatchDownloadAnalyze').addEventListener('click', () => runBatchSelected('download_and_analyze'));

  // Tabs
  document.querySelectorAll('.tab-btn').forEach((btn) => {
    btn.addEventListener('click', () => switchLessonTab(btn.dataset.tab));
  });

  // Modals close
  document.querySelectorAll('[data-close]').forEach((btn) => {
    btn.addEventListener('click', () => $(btn.dataset.close).classList.add('hidden'));
  });

  // New Lesson Wizard
  ['nlSubject', 'nlTitle', 'nlWeek', 'nlSession', 'nlOutputDir'].forEach((id) => {
    $(id).addEventListener('input', updateNewLessonPreviewPath);
  });
  $('btnNlPickDir').addEventListener('click', () => pickNative('folder', '选择本节课保存根目录', (p) => { $('nlOutputDir').value = p; updateNewLessonPreviewPath(); }));
  $('btnNlBrowseDir').addEventListener('click', () => openFsBrowser({ mode: 'dir', title: '选择本节课保存根目录', startPath: $('nlOutputDir').value, onSelect: (p) => { $('nlOutputDir').value = p; updateNewLessonPreviewPath(); } }));
  $('btnNlPickVideo').addEventListener('click', () => pickNative('video', '选择课程视频文件', (p) => { $('nlSource').value = p; }));
  $('btnNlBrowseVideo').addEventListener('click', () => openFsBrowser({ mode: 'video', title: '选择课程视频文件', onSelect: (p) => { $('nlSource').value = p; } }));

  $('btnConfirmNewLesson').addEventListener('click', async () => {
    const payload = {
      subject: $('nlSubject').value.trim(),
      title: $('nlTitle').value.trim(),
      week: parseInt($('nlWeek').value || '1', 10),
      session: parseInt($('nlSession').value || '1', 10),
      date: $('nlDate').value,
      output_dir: $('nlOutputDir').value.trim(),
      source: $('nlSource').value.trim(),
      auto_run: $('nlAutoRun').checked,
      roi: [
        parseInt($('nlRoiX0').value || '0', 10),
        parseInt($('nlRoiY0').value || '0', 10),
        parseInt($('nlRoiX1').value || '1920', 10),
        parseInt($('nlRoiY1').value || '1080', 10),
      ],
    };
    try {
      const res = await api('/api/lessons/init', { method: 'POST', body: JSON.stringify(payload) });
      $('modalNewLesson').classList.add('hidden');
      toast('课程已创建！', 'ok');
      await loadLessons(false);
      await selectLesson(res.path);
      if (res.download && !res.download.started) {
        toast(res.download.message || '请前往素材页完成直链发现', 'ok');
        switchLessonTab('setup');
      }
    } catch (err) {
      toast(err.message, 'error');
    }
  });

  // Lesson Header Actions
  $('btnRevealLesson').addEventListener('click', () => state.activeLessonPath && window.revealPath(encodeURIComponent(state.activeLessonPath)));
  const runAction = async (action, label) => {
    if (!state.activeLessonPath) return;
    try {
      toast(`正在执行：${label}...`, 'ok');
      const res = await api('/api/lesson/action', { method: 'POST', body: JSON.stringify({ path: state.activeLessonPath, action }) });
      if (res.detail) applyLessonDetail(res.detail);
      toast(`${label} 完成${res.output ? '：' + res.output.slice(0, 80) : ''}`, 'ok');
    } catch (err) {
      toast(err.message, 'error');
    }
  };
  $('btnRunPipeline').addEventListener('click', () => runAction('run', '启动流水线'));
  $('btnStopPipeline').addEventListener('click', () => runAction('stop', '停止后台任务'));
  $('btnVerify').addEventListener('click', () => runAction('verify', '完整性校验'));
  $('btnInspectVerify').addEventListener('click', () => runAction('verify', '完整性校验'));
  $('btnRender').addEventListener('click', () => runAction('render', '重新渲染离线 HTML'));
  $('btnFreeze').addEventListener('click', () => runAction('freeze', '固定缓存指纹'));
  $('btnCleanup').addEventListener('click', () => {
    if (confirm('确认清理本课大体积音视频文件？仅在报告校验通过后执行，将保留转写、板书图、报告与 SHA-256 来源登记。')) {
      runAction('cleanup', '音视频清理');
    }
  });

  $('btnRefreshDetail').addEventListener('click', async () => {
    if (!state.activeLessonPath) return;
    const res = await api(`/api/lesson/detail?path=${encodeURIComponent(state.activeLessonPath)}`);
    applyLessonDetail(res.data);
    toast('已刷新状态', 'ok');
  });

  // Log switcher
  $('logSourceSelect').addEventListener('change', async () => {
    if (!state.activeLessonPath) return;
    const src = $('logSourceSelect').value;
    const res = await api(`/api/lesson/logs?path=${encodeURIComponent(state.activeLessonPath)}&source=${src}`);
    $('liveLogConsole').textContent = res.data.content || '该日志暂无内容';
  });
  $('btnCopyLog').addEventListener('click', () => {
    navigator.clipboard.writeText($('liveLogConsole').textContent || '');
    toast('已复制日志到剪贴板', 'ok');
  });

  // Setup Tab: Video & ROI & Docs
  $('btnPickVideoNative').addEventListener('click', () => pickNative('video', '选择课程视频文件', (p) => { $('setupVideoSource').value = p; }));
  $('btnBrowseVideo').addEventListener('click', () => openFsBrowser({ mode: 'video', title: '选择课程视频文件', onSelect: (p) => { $('setupVideoSource').value = p; } }));
  $('btnStartDownload').addEventListener('click', async () => {
    if (!state.activeLessonPath) return;
    const source = $('setupVideoSource').value.trim();
    if (!source) return toast('请输入本地视频路径或直链 URL', 'error');
    try {
      const res = await api('/api/lesson/download', {
        method: 'POST',
        body: JSON.stringify({ path: state.activeLessonPath, source, continue_pipeline: $('setupContinuePipeline').checked }),
      });
      if (res.detail) applyLessonDetail(res.detail);
      const box = $('downloadPlanMsg');
      box.classList.remove('hidden');
      if (res.data.started) {
        box.textContent = `✓ 已启动后台获取任务（${res.data.plan.route}），可在「流程表与实时进度」标签查看进度。`;
        toast('已开始登记/下载视频', 'ok');
        switchLessonTab('pipeline');
      } else {
        box.textContent = `${res.data.message}（路由：${res.data.plan.route}；请求文件：${res.data.plan.request_file}）`;
      }
    } catch (err) {
      toast(err.message, 'error');
    }
  });

  $('btnLoadPreviewFromSource').addEventListener('click', () => loadVideoPreview($('setupVideoSource').value.trim()));
  $('btnLoadLessonVideoFrame').addEventListener('click', () => {
    const p = state.activeDetail?.video_path || $('setupVideoSource').value.trim();
    loadVideoPreview(p);
  });
  $('btnRoiFull').addEventListener('click', () => {
    if (state.roiVideo) setRoiInputs([0, 0, state.roiVideo.width, state.roiVideo.height]);
    else setRoiInputs([0, 0, 1920, 1080]);
  });
  document.querySelectorAll('#roiScrubberBar .btn-chip').forEach((btn) => {
    btn.addEventListener('click', () => {
      if (!state.roiVideo) return;
      loadVideoPreview(state.roiVideo.path, state.roiVideo.duration * parseFloat(btn.dataset.pct));
    });
  });
  $('btnSeekPreview').addEventListener('click', () => {
    if (!state.roiVideo) return;
    loadVideoPreview(state.roiVideo.path, parseFloat($('roiTimestampInput').value || '0'));
  });
  $('btnSaveRoi').addEventListener('click', async () => {
    if (!state.activeLessonPath) return;
    try {
      const res = await api('/api/lesson/roi', {
        method: 'POST',
        body: JSON.stringify({
          path: state.activeLessonPath,
          roi: getRoiInputs(),
          sample_seconds: parseInt($('roiSampleSeconds').value || '25', 10),
        }),
      });
      applyLessonDetail(res.detail);
      toast('板书 ROI 与抽帧设置已保存至 lesson.yaml', 'ok');
    } catch (err) {
      toast(err.message, 'error');
    }
  });

  // PDF Textbook
  const inspectSelectedPdf = async (p) => {
    $('docPdfPath').value = p;
    try {
      const res = await api('/api/pdf/info', { method: 'POST', body: JSON.stringify({ path: p }) });
      $('docPdfMeta').textContent = `已识别 PDF：共 ${res.data.pages} 页 · ${fmtBytes(res.data.size_bytes)}`;
      if (!$('docTitle').value.trim()) $('docTitle').value = res.data.title;
    } catch (err) {
      $('docPdfMeta').textContent = `无法读取 PDF 元信息：${err.message}`;
    }
  };
  $('btnPickPdfNative').addEventListener('click', () => pickNative('pdf', '选择参考教材 PDF', inspectSelectedPdf));
  $('btnBrowsePdf').addEventListener('click', () => openFsBrowser({ mode: 'pdf', title: '选择参考教材 PDF', onSelect: inspectSelectedPdf }));
  $('btnSaveDocument').addEventListener('click', async () => {
    if (!state.activeLessonPath) return;
    const rawRanges = $('docPageRanges').value.trim();
    const pages = rawRanges.split(/[,，\s]+/).filter(Boolean).map((part) => {
      const [a, b] = part.split('-').map((x) => parseInt(x, 10));
      return [a, Number.isFinite(b) ? b : a];
    }).filter(([a, b]) => Number.isFinite(a) && Number.isFinite(b));
    const visualPages = $('docVisualPages').value.trim().split(/[,，\s]+/).map((x) => parseInt(x, 10)).filter(Number.isFinite);
    try {
      toast('正在解析指定教材页...', 'ok');
      const res = await api('/api/lesson/documents', {
        method: 'POST',
        body: JSON.stringify({
          path: state.activeLessonPath,
          source: $('docPdfPath').value.trim(),
          id: $('docId').value.trim() || 'textbook',
          title: $('docTitle').value.trim() || '参考教材',
          pages,
          visual_pages: visualPages,
          printed_offset: $('docPrintedOffset').value.trim(),
        }),
      });
      applyLessonDetail(res.detail);
      toast('教材页级解析已完成并挂载！', 'ok');
    } catch (err) {
      toast(err.message, 'error');
    }
  });

  // Frames Gallery & Lightbox
  $('frameSearchInput').addEventListener('input', renderFramesGallery);
  $('btnReloadFrames').addEventListener('click', loadFramesGallery);
  $('btnLbBoard').addEventListener('click', () => {
    if (!state.lightboxItem) return;
    $('lbImage').src = lessonFileUrl(state.activeLessonPath, state.lightboxItem.board_rel);
    $('btnLbBoard').className = 'btn btn-secondary btn-sm';
    $('btnLbFull').className = 'btn btn-ghost btn-sm';
  });
  $('btnLbFull').addEventListener('click', () => {
    if (!state.lightboxItem) return;
    $('lbImage').src = lessonFileUrl(state.activeLessonPath, state.lightboxItem.full_rel);
    $('btnLbFull').className = 'btn btn-secondary btn-sm';
    $('btnLbBoard').className = 'btn btn-ghost btn-sm';
  });

  // Doctor & Global Settings
  $('btnRunDoctor').addEventListener('click', loadDoctor);
  $('btnPickOutputsNative').addEventListener('click', () => pickNative('folder', '选择全局默认课程保存目录', (p) => { $('cfgOutputsDir').value = p; }));
  $('btnBrowseOutputs').addEventListener('click', () => openFsBrowser({ mode: 'dir', title: '选择全局默认课程保存目录', startPath: $('cfgOutputsDir').value, onSelect: (p) => { $('cfgOutputsDir').value = p; } }));
  $('btnBrowseModelCache').addEventListener('click', () => openFsBrowser({ mode: 'dir', title: '选择模型缓存目录', startPath: $('cfgModelCache').value, onSelect: (p) => { $('cfgModelCache').value = p; } }));
  $('btnPickCodexBin').addEventListener('click', () => pickNative('file', '选择 Codex CLI 可执行文件', (p) => { $('cfgCodexBin').value = p; updateCodexCommandPreview(); }));
  $('btnScanCodexModels').addEventListener('click', async () => {
    await loadCodexModels();
    toast('已刷新本机 Codex 模型列表', 'ok');
  });
  $('btnTestCodex').addEventListener('click', async () => {
    try {
      const res = await api('/api/codex/test', {
        method: 'POST',
        body: JSON.stringify({
          agent: {
            codex_bin: $('cfgCodexBin').value.trim(),
            model: $('cfgCodexModel').value.trim(),
            reasoning_effort: $('cfgCodexEffort').value.trim(),
          },
        }),
      });
      toast(`Codex CLI 测试通过：${res.data.version || res.data.codex_bin}`, 'ok');
    } catch (err) {
      toast(err.message, 'error');
    }
  });
  ['cfgCodexBin', 'cfgCodexModel', 'cfgCodexEffort', 'cfgCodexSandbox', 'cfgCodexProfile', 'cfgCodexExtraArgs'].forEach((id) => {
    $(id).addEventListener('input', updateCodexCommandPreview);
    $(id).addEventListener('change', updateCodexCommandPreview);
  });
  $('btnSaveSettings').addEventListener('click', saveAllGlobalSettings);
  $('btnSaveSettingsTop').addEventListener('click', saveAllGlobalSettings);

  // Built-in FS Browser controls
  $('btnFsGo').addEventListener('click', () => refreshFsBrowser($('fsCurrentInput').value.trim()));
  $('fsCurrentInput').addEventListener('keydown', (e) => e.key === 'Enter' && refreshFsBrowser($('fsCurrentInput').value.trim()));
  $('btnFsMkdir').addEventListener('click', async () => {
    const name = prompt('输入新文件夹名称：');
    if (!name || !name.trim()) return;
    try {
      const res = await api('/api/fs/mkdir', { method: 'POST', body: JSON.stringify({ parent: state.fsBrowser.current, name: name.trim() }) });
      await refreshFsBrowser(res.path);
      toast('已创建文件夹', 'ok');
    } catch (err) {
      toast(err.message, 'error');
    }
  });
  $('btnFsConfirm').addEventListener('click', () => {
    const chosen = state.fsBrowser.selected || (state.fsBrowser.mode === 'dir' ? state.fsBrowser.current : '');
    if (!chosen) return toast('请先点击选择一个文件', 'error');
    $('modalFsBrowser').classList.add('hidden');
    if (state.fsBrowser.onSelect) state.fsBrowser.onSelect(chosen);
  });

  initRoiCanvasEvents();
}

/* -------------------- Bootstrap -------------------- */

(async function init() {
  bindEvents();
  await loadConfig();
  loadDoctor();
  await loadLessons(true);
})();
