const form = document.getElementById('uploadForm');
const dropzone = document.getElementById('dropzone');
const fileInput = document.getElementById('videoInput');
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
const metaLanguage = document.getElementById('metaLanguage');
const metaTranslation = document.getElementById('metaTranslation');
const metaFps = document.getElementById('metaFps');
const metaTc = document.getElementById('metaTc');

let pollTimer = null;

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
    const res = await fetch(`/api/jobs/${jobId}`);
    const data = await res.json();
    if (!data.ok) throw new Error(data.error || '상태 조회 실패');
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

dropzone.addEventListener('click', () => fileInput.click());
dropzone.addEventListener('keydown', (event) => {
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
    e.preventDefault();
    e.stopPropagation();
    dropzone.classList.add('dragover');
  });
});
['dragleave', 'drop'].forEach((evt) => {
  dropzone.addEventListener(evt, (e) => {
    e.preventDefault();
    e.stopPropagation();
    dropzone.classList.remove('dragover');
  });
});
dropzone.addEventListener('drop', (e) => {
  const file = e.dataTransfer?.files?.[0];
  if (file) setFile(file);
});

form.addEventListener('submit', async (event) => {
  event.preventDefault();
  resetMessages();
  const file = fileInput.files?.[0];
  if (!file) {
    showError('영상 또는 오디오 파일을 먼저 선택해 주세요.');
    return;
  }

  submitBtn.disabled = true;
  setStatus('processing', '업로드 및 작업 생성 중', 5);

  const formData = new FormData(form);
  formData.set('video', file);

  try {
    const res = await fetch('/api/jobs', {
      method: 'POST',
      body: formData,
    });
    const data = await res.json();
    if (!data.ok) throw new Error(data.error || '작업 생성 실패');
    setStatus('processing', '서버에서 작업 큐에 등록됨', 10);
    pollJob(data.job_id);
  } catch (error) {
    submitBtn.disabled = false;
    setStatus('error', '업로드 실패', 100);
    showError(error.message || '업로드 중 오류가 발생했습니다.');
  }
});
