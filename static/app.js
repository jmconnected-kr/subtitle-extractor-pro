const form = document.getElementById('uploadForm');
const dropzone = document.getElementById('dropzone');
const fileInput = document.getElementById('videoInput');
const youtubeUrl = document.getElementById('youtubeUrl');
const uploadPanel = document.getElementById('uploadPanel');
const youtubePanel = document.getElementById('youtubePanel');
const selectedFile = document.getElementById('selectedFile');
const submitBtn = document.getElementById('submitBtn');
const statusBadge = document.getElementById('statusBadge');
const progressFill = document.getElementById('progressFill');
const progressText = document.getElementById('progressText');
const statusStep = document.getElementById('statusStep');
const errorBox = document.getElementById('errorBox');
const resultBox = document.getElementById('resultBox');
const previewBox = document.getElementById('previewBox');
const downloadList = document.getElementById('downloadList');
const metaSource = document.getElementById('metaSource');
const metaLanguage = document.getElementById('metaLanguage');
const metaTranslation = document.getElementById('metaTranslation');
const metaFps = document.getElementById('metaFps');
const metaTc = document.getElementById('metaTc');

let pollTimer = null;

async function safeJsonFetch(url, options = {}) {
  const res = await fetch(url, options);
  const raw = await res.text();
  let data = null;

  try {
    data = raw ? JSON.parse(raw) : {};
  } catch (err) {
    const snippet = raw.slice(0, 180).replace(/\s+/g, ' ').trim();
    throw new Error(`서버가 JSON 대신 다른 응답을 반환했습니다. 보통 500/502/413 오류일 수 있습니다. 응답 코드: ${res.status}. 미리보기: ${snippet || 'empty response'}`);
  }

  if (!res.ok || data?.ok === false) {
    throw new Error(data?.error || `요청 실패 (HTTP ${res.status})`);
  }

  return data;
}

function currentSourceMode() {
  return form.querySelector('input[name="source_mode"]:checked')?.value || 'upload';
}

function updateSourceModeUI() {
  const mode = currentSourceMode();
  document.querySelectorAll('.source-option').forEach((el) => {
    const radio = el.querySelector('input[type="radio"]');
    el.classList.toggle('active', radio?.checked);
  });

  const isUpload = mode === 'upload';
  uploadPanel.classList.toggle('hidden-panel', !isUpload);
  youtubePanel.classList.toggle('hidden-panel', isUpload);
}

function setFile(file) {
  const dt = new DataTransfer();
  dt.items.add(file);
  fileInput.files = dt.files;
  selectedFile.textContent = `${file.name} · ${(file.size / (1024 * 1024)).toFixed(2)} MB`;
}

function setStatus(status, text, progress = 0) {
  statusBadge.className = `status-badge ${status}`;
  statusBadge.textContent =
    status === 'processing' ? '처리 중' : status === 'done' ? '완료' : status === 'error' ? '오류' : '대기';
  statusStep.textContent = text;
  progressFill.style.width = `${progress}%`;
  progressText.textContent = `${progress}%`;
}

function resetMessages() {
  errorBox.classList.add('hidden');
  errorBox.textContent = '';
  resultBox.classList.add('hidden');
  previewBox.textContent = '';
  downloadList.innerHTML = '';
}

function showError(message) {
  errorBox.textContent = message;
  errorBox.classList.remove('hidden');
}

function renderResult(result) {
  metaSource.textContent = result.source_mode === 'youtube' ? '유튜브 링크' : '파일 업로드';
  metaLanguage.textContent = result.detected_language || '-';
  metaTranslation.textContent = result.translation_target || '-';
  metaFps.textContent = result.fps || '-';
  metaTc.textContent = result.start_tc || '-';
  previewBox.textContent = result.preview || '';
  downloadList.innerHTML = '';
  (result.files || []).forEach((item) => {
    const link = document.createElement('a');
    link.href = item.url;
    link.textContent = item.label;
    link.setAttribute('download', '');
    downloadList.appendChild(link);
  });
  resultBox.classList.remove('hidden');
}

async function pollJob(jobId) {
  if (pollTimer) clearTimeout(pollTimer);
  try {
    const data = await safeJsonFetch(`/api/jobs/${jobId}`);
    const job = data.job;
    setStatus(job.status === 'queued' ? 'processing' : job.status, job.step || '', job.progress || 0);

    if (job.status === 'done') {
      submitBtn.disabled = false;
      renderResult(job.result || {});
      return;
    }
    if (job.status === 'error') {
      submitBtn.disabled = false;
      showError(job.error || '처리 중 오류가 발생했습니다.');
      return;
    }
    pollTimer = setTimeout(() => pollJob(jobId), 1500);
  } catch (error) {
    submitBtn.disabled = false;
    setStatus('error', '상태 조회 실패', 100);
    showError(error.message || '상태 조회에 실패했습니다.');
  }
}

dropzone.addEventListener('click', () => {
  if (currentSourceMode() === 'upload') fileInput.click();
});
dropzone.addEventListener('keydown', (event) => {
  if (currentSourceMode() !== 'upload') return;
  if (event.key === 'Enter' || event.key === ' ') {
    event.preventDefault();
    fileInput.click();
  }
});
fileInput.addEventListener('change', () => {
  if (fileInput.files?.[0]) setFile(fileInput.files[0]);
});
['dragenter', 'dragover'].forEach((evt) => {
  dropzone.addEventListener(evt, (e) => {
    if (currentSourceMode() !== 'upload') return;
    e.preventDefault();
    e.stopPropagation();
    dropzone.classList.add('dragover');
  });
});
['dragleave', 'drop'].forEach((evt) => {
  dropzone.addEventListener(evt, (e) => {
    if (currentSourceMode() !== 'upload') return;
    e.preventDefault();
    e.stopPropagation();
    dropzone.classList.remove('dragover');
  });
});
dropzone.addEventListener('drop', (e) => {
  if (currentSourceMode() !== 'upload') return;
  const file = e.dataTransfer?.files?.[0];
  if (file) setFile(file);
});

document.querySelectorAll('input[name="source_mode"]').forEach((radio) => {
  radio.addEventListener('change', updateSourceModeUI);
});
updateSourceModeUI();

form.addEventListener('submit', async (event) => {
  event.preventDefault();
  resetMessages();

  const mode = currentSourceMode();
  const file = fileInput.files?.[0];
  const url = (youtubeUrl.value || '').trim();

  if (mode === 'upload' && !file) {
    showError('영상 또는 오디오 파일을 먼저 선택해 주세요.');
    return;
  }
  if (mode === 'youtube' && !url) {
    showError('유튜브 링크를 입력해 주세요.');
    return;
  }

  submitBtn.disabled = true;
  setStatus('processing', mode === 'youtube' ? '유튜브 링크 작업 생성 중' : '업로드 및 작업 생성 중', 5);

  const formData = new FormData(form);
  if (mode === 'upload' && file) {
    formData.set('video', file);
  }

  try {
    const data = await safeJsonFetch('/api/jobs', {
      method: 'POST',
      body: formData,
    });
    setStatus('processing', '서버에서 작업 큐에 등록됨', 10);
    pollJob(data.job_id);
  } catch (error) {
    submitBtn.disabled = false;
    setStatus('error', '작업 시작 실패', 100);
    showError(error.message || '작업 시작 중 오류가 발생했습니다.');
  }
});
