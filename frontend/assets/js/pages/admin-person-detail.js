import { api } from '../api.js';
import { renderAdminShell } from '../layout.js';
import { esc, thumbImg } from '../utils.js';
import { openLightbox } from '../lightbox.js';

const MATCHED_PAGE_SIZE = 200;
const LABELED_PAGE_SIZE = 200;
const REVIEW_POLL_INTERVAL = 5000;
let _matchedSelected = new Set();
let _matchedOffset = 0;
let _matchedMaxScore = null;   // 0~1 또는 null(전체) — % 임계값 미리보기용
let _matchedFaces = [];        // 로드된 추정 얼굴 누적 — 리스트 보기 재렌더용
let _labeledOffset = 0;
let _labeledFaces = [];        // 로드된 확정 얼굴 누적 — 라이트박스 인덱스·리스트 보기 재렌더용
let _labeledSelected = new Set();
// 확정 얼굴 정렬·검색 — 같은 인물 안에서 확정 해제 등으로 재렌더돼도 유지되도록
// 인물이 바뀔 때만 초기화한다(_labeledFilterPersonId 비교).
const LABELED_SORT_OPTIONS = [
  ['added_desc', '최근 추가순'],
  ['added_asc', '오래된 추가순'],
  ['labeled_desc', '최근 확정순'],
  ['mtime_desc', '파일 날짜 최신순'],
  ['mtime_asc', '파일 날짜 오래된순'],
  ['path_asc', '경로순'],
];
let _labeledSort = 'added_desc';
let _labeledQuery = '';
let _labeledFilterPersonId = null;
let _labeledSearchTimer = null;
let _coverFaceId = null;       // 현재 인물 커버로 지정된 face_id(자동 폴백 포함, GET 응답 그대로)
let _viewMode = 'grid';        // 'grid' | 'list' — 추정·확정 얼굴 공통 보기 모드
let _reviewCandidates = [];    // 무시 얼굴 재검토 후보 — 클라이언트 로컬 숨기기 반영용
let _reviewDismissed = new Set();
let _reviewPollTimer = null;
// SPA 네비게이션 가드 — 같은 동적 라우트(/admin/people/:id)에서 id만 바뀌는 경우
// DOM 요소는 그대로라 존재 여부만으로는 이전 폴링을 못 끊는다. 렌더할 때마다
// 새 토큰을 발급해 이전 회차의 setInterval 콜백이 자기 토큰이 최신이 아니면
// 스스로 정지하도록 한다.
let _reviewPollToken = null;

export async function renderAdminPersonDetail(personId) {
  _matchedSelected = new Set();
  _matchedOffset = 0;
  _matchedMaxScore = null;
  _matchedFaces = [];
  _labeledOffset = 0;
  _labeledFaces = [];
  _labeledSelected = new Set();
  if (_labeledFilterPersonId !== personId) {
    _labeledFilterPersonId = personId;
    _labeledSort = 'added_desc';
    _labeledQuery = '';
  }
  clearTimeout(_labeledSearchTimer);
  _viewMode = 'grid';
  _coverFaceId = null;
  _reviewCandidates = [];
  _reviewDismissed = new Set();
  stopReviewPoll();
  const pollToken = {};
  _reviewPollToken = pollToken;
  let person;
  try {
    person = await api.get(`/api/admin/people/${personId}`);
  } catch {
    window.navigate('/admin/people', true);
    return;
  }
  _coverFaceId = person.cover_face_id ?? null;
  const people = await api.get('/api/admin/people');

  renderAdminShell(`
    <div class="page-header">
      <div>
        <h1 class="page-title">${esc(person.name)}
          <button class="btn btn-ghost btn-sm" id="btn-rename" title="이름 변경">✎</button>
        </h1>
        <p class="page-subtitle">확정 ${person.labeled_count.toLocaleString()} · 추정 ${person.matched_count.toLocaleString()}</p>
      </div>
      <div style="display:flex;gap:8px;flex-wrap:wrap">
        <a href="/admin/people" class="btn btn-ghost" data-link>← 인물 목록</a>
        <a href="/admin/people/${personId}/photos" class="btn btn-ghost" data-link>전체 사진</a>
        <a href="/admin/people/${personId}/slideshow" class="btn btn-ghost" data-link>▶ 슬라이드쇼</a>
        <button class="btn btn-primary" id="btn-make-album">이 인물로 앨범 만들기</button>
        <button class="btn btn-ghost" id="btn-delete" style="color:var(--error)">삭제</button>
      </div>
    </div>

    <div style="display:flex;justify-content:flex-end;margin-bottom:8px">
      <div class="view-toggle">
        <button type="button" class="btn btn-ghost btn-sm active" id="btn-view-grid" title="그리드 보기">⊞</button>
        <button type="button" class="btn btn-ghost btn-sm" id="btn-view-list" title="리스트 보기">☰</button>
      </div>
    </div>

    <h3 class="section-title">추정 얼굴 <span class="text-muted">— 틀린 것만 선택 해제한 뒤 확정하세요</span></h3>
    <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:10px">
      <button class="btn btn-ghost btn-sm" id="btn-select-all">전체 선택</button>
      <button class="btn btn-ghost btn-sm" id="btn-select-none">전체 해제</button>
      <button class="btn btn-primary btn-sm" id="btn-confirm-selected" disabled>선택 확정</button>
      <button class="btn btn-ghost btn-sm" id="btn-ignore-selected" disabled>선택 무시</button>
      <select id="reassign-person" class="form-input" style="width:auto;max-width:180px">
        ${people.filter(p => p.id !== Number(personId))
          .sort((a, b) => a.name.localeCompare(b.name, 'ko'))
          .map(p => `<option value="${p.id}">${esc(p.name)}</option>`).join('')}
      </select>
      <button class="btn btn-ghost btn-sm" id="btn-reassign-selected" disabled>다른 인물로 지정</button>
      <span style="flex:1"></span>
      <input type="number" id="confirm-threshold" class="form-input" style="width:64px" min="0" max="100" value="70">
      <span class="text-muted" style="font-size:13px">% 이상</span>
      <button class="btn btn-ghost btn-sm" id="btn-confirm-threshold" disabled>자동 확정</button>
    </div>
    <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:10px">
      <input type="number" id="jump-score" class="form-input" style="width:64px" min="0" max="100" placeholder="80">
      <span class="text-muted" style="font-size:13px">% 이하부터 보기</span>
      <button class="btn btn-ghost btn-sm" id="btn-jump-score">이동</button>
      <span class="text-muted" id="jump-status" style="font-size:13px"></span>
    </div>
    <div id="matched-content"><div class="loading"></div></div>
    <div style="margin-top:10px;text-align:center">
      <button class="btn btn-ghost btn-sm" id="btn-matched-more" style="display:none">더 보기</button>
    </div>

    <h3 class="section-title" style="margin-top:28px">확정 얼굴</h3>
    <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:10px">
      <select id="labeled-sort" class="form-input" style="width:auto">
        ${LABELED_SORT_OPTIONS.map(([v, label]) =>
          `<option value="${v}"${v === _labeledSort ? ' selected' : ''}>${label}</option>`).join('')}
      </select>
      <input type="search" id="labeled-search" class="form-input" style="width:auto;flex:1;min-width:160px;max-width:320px"
             placeholder="파일명·경로 검색" value="${esc(_labeledQuery)}">
    </div>
    <div id="labeled-toolbar" style="display:none;margin-bottom:10px">
      <button class="btn btn-ghost btn-sm" id="btn-labeled-unlabel-selected" disabled>선택 확정 해제</button>
    </div>
    <div id="labeled-content"><div class="loading"></div></div>
    <div style="margin-top:10px;text-align:center">
      <button class="btn btn-ghost btn-sm" id="btn-labeled-more" style="display:none">더 보기</button>
    </div>

    <h3 class="section-title" style="margin-top:28px">무시 얼굴 재검토</h3>
    <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:10px">
      <button class="btn btn-ghost btn-sm" id="btn-review-ignored">🔍 무시 얼굴에서 이 인물 찾기</button>
      <span class="text-muted" id="review-status-line" style="font-size:13px"></span>
    </div>
    <div id="review-content"></div>
  `, '/admin/people');

  document.getElementById('btn-view-grid').addEventListener('click', () => setViewMode('grid', personId));
  document.getElementById('btn-view-list').addEventListener('click', () => setViewMode('list', personId));

  document.getElementById('btn-select-all').addEventListener('click', () => setAllMatchedSelected(true));
  document.getElementById('btn-select-none').addEventListener('click', () => setAllMatchedSelected(false));
  document.getElementById('btn-confirm-selected').addEventListener('click', () => confirmSelected(personId));
  document.getElementById('btn-ignore-selected').addEventListener('click', () => ignoreSelected(personId));
  document.getElementById('btn-reassign-selected').addEventListener('click', () => reassignSelected(personId));
  document.getElementById('btn-confirm-threshold').addEventListener('click', () => confirmByThreshold(personId));
  document.getElementById('btn-jump-score').addEventListener('click', () => jumpToScore(personId));
  document.getElementById('btn-matched-more').addEventListener('click', () => {
    _matchedOffset += MATCHED_PAGE_SIZE;
    loadMatchedFaces(personId, { append: true });
  });
  document.getElementById('btn-labeled-more').addEventListener('click', () => {
    _labeledOffset += LABELED_PAGE_SIZE;
    loadLabeledFaces(personId, { append: true });
  });
  document.getElementById('btn-labeled-unlabel-selected').addEventListener('click', () => unlabelSelectedLabeled(personId));
  document.getElementById('labeled-sort').addEventListener('change', (e) => {
    _labeledSort = e.target.value;
    reloadLabeledFaces(personId);
  });
  const labeledSearch = document.getElementById('labeled-search');
  let labeledComposing = false;
  const scheduleLabeledSearch = () => {
    clearTimeout(_labeledSearchTimer);
    _labeledSearchTimer = setTimeout(() => {
      const q = labeledSearch.value.trim();
      if (q === _labeledQuery) return;
      _labeledQuery = q;
      reloadLabeledFaces(personId);
    }, 300);
  };
  // 한글 IME 조합 중에는 요청하지 않음 — 조합 완료(compositionend) 시점에 검색
  labeledSearch.addEventListener('compositionstart', () => { labeledComposing = true; });
  labeledSearch.addEventListener('compositionend', () => { labeledComposing = false; scheduleLabeledSearch(); });
  labeledSearch.addEventListener('input', () => { if (!labeledComposing) scheduleLabeledSearch(); });
  document.getElementById('btn-review-ignored').addEventListener('click', () => startReview(personId));

  document.getElementById('btn-rename').addEventListener('click', async () => {
    const name = prompt('새 이름', person.name);
    if (!name?.trim() || name.trim() === person.name) return;
    try {
      await api.put(`/api/admin/people/${personId}`, { name: name.trim() });
      renderAdminPersonDetail(personId);
    } catch (e) { alert(e.message); }
  });

  document.getElementById('btn-delete').addEventListener('click', async () => {
    if (!confirm(`'${person.name}' 인물을 삭제할까요?\n(얼굴 라벨도 함께 삭제되며 사진 원본은 영향 없음)`)) return;
    try {
      await api.delete(`/api/admin/people/${personId}`);
      window.navigate('/admin/people');
    } catch (e) { alert(e.message); }
  });

  document.getElementById('btn-make-album').addEventListener('click', async () => {
    try {
      const { photos } = await api.get(`/api/admin/people/${personId}/photos?source=labeled`);
      if (!photos.length) { alert('이 인물의 사진이 없습니다.'); return; }
      const name = prompt(`사진 ${photos.length.toLocaleString()}장으로 앨범을 만듭니다.\n앨범 이름:`, person.name);
      if (!name?.trim()) return;
      const album = await api.post('/api/admin/albums', {
        name: name.trim(),
        description: `${person.name} 인물 앨범 (AI 자동 분류)`,
        photo_paths: photos,
      });
      window.navigate(`/admin/albums/${album.id}`);
    } catch (e) { alert(e.message); }
  });

  await Promise.all([
    loadMatchedFaces(personId),
    loadLabeledFaces(personId),
    initReview(personId, pollToken),
  ]);
}

// ── 보기 모드 (그리드 ↔ 리스트) — 재조회 없이 캐시된 얼굴 목록을 재렌더 ──

function setViewMode(mode, personId) {
  if (_viewMode === mode) return;
  _viewMode = mode;
  document.getElementById('btn-view-grid').classList.toggle('active', mode === 'grid');
  document.getElementById('btn-view-list').classList.toggle('active', mode === 'list');
  document.getElementById('labeled-toolbar').style.display = mode === 'list' ? '' : 'none';
  if (mode !== 'list') _labeledSelected.clear();
  renderMatchedContent();
  renderLabeledContent(personId);
}

// ── 추정 얼굴: 기본 전체 선택, 틀린 것만 클릭해 제외 후 일괄 확정 ─────────

async function loadMatchedFaces(personId, { append = false } = {}) {
  const moreBtn = document.getElementById('btn-matched-more');
  try {
    const scoreParam = _matchedMaxScore != null ? `&max_score=${_matchedMaxScore}` : '';
    const { faces } = await api.get(
      `/api/admin/people/${personId}/faces?source=matched&limit=${MATCHED_PAGE_SIZE}&offset=${_matchedOffset}${scoreParam}`
    );
    if (!document.getElementById('matched-content')) return; // 페이지 이탈

    // 자동 확정 버튼은 필터 없는 최초 로드 기준으로만 활성/비활성 판단
    if (!append && _matchedOffset === 0 && _matchedMaxScore == null) {
      document.getElementById('btn-confirm-threshold').disabled = faces.length === 0;
    }

    const jumpStatus = document.getElementById('jump-status');
    if (jumpStatus) {
      jumpStatus.textContent = _matchedMaxScore != null
        ? `${Math.round(_matchedMaxScore * 100)}% 이하부터 보는 중`
        : '';
    }

    if (!append) _matchedFaces = [];
    faces.forEach(f => _matchedSelected.add(f.face_id));  // 기본 전체 선택
    _matchedFaces.push(...faces);

    renderMatchedContent();
    moreBtn.style.display = faces.length === MATCHED_PAGE_SIZE ? '' : 'none';
  } catch (e) {
    document.getElementById('matched-content').innerHTML = `<div class="alert alert-error">${esc(e.message)}</div>`;
  }
}

function renderMatchedContent() {
  const el = document.getElementById('matched-content');
  if (!el) return;
  if (!_matchedFaces.length) {
    el.innerHTML = `<p class="text-muted">${_matchedMaxScore != null ? '해당 점수 이하 추정 얼굴이 없습니다.' : '추정 얼굴이 없습니다.'}</p>`;
    updateMatchedToolbar();
    return;
  }
  el.innerHTML = _viewMode === 'list'
    ? `<div class="photo-list" id="matched-grid"></div>`
    : `<div class="face-grid" id="matched-grid"></div>`;
  const grid = document.getElementById('matched-grid');
  const renderFn = _viewMode === 'list' ? matchedFaceListItem : matchedFaceCard;
  grid.innerHTML = _matchedFaces.map(f => renderFn(f, _matchedSelected.has(f.face_id))).join('');
  grid.querySelectorAll('.selectable-face').forEach(card => {
    const id = Number(card.dataset.face);
    card.addEventListener('click', () => {
      if (_matchedSelected.has(id)) { _matchedSelected.delete(id); card.classList.remove('selected'); }
      else                          { _matchedSelected.add(id);    card.classList.add('selected'); }
      const cb = card.querySelector('input[type=checkbox]');
      if (cb) cb.checked = _matchedSelected.has(id);
      updateMatchedToolbar();
    });
  });
  updateMatchedToolbar();
}

function jumpToScore(personId) {
  const raw = document.getElementById('jump-score').value.trim();
  if (raw === '') {
    _matchedMaxScore = null;
  } else {
    const pct = Number(raw);
    if (!Number.isFinite(pct) || pct < 0 || pct > 100) { alert('0~100 사이 값을 입력하세요'); return; }
    _matchedMaxScore = pct / 100;
  }
  _matchedOffset = 0;
  _matchedSelected.clear();
  loadMatchedFaces(personId, { append: false });
}

function matchedFaceCard(f, isSelected) {
  const score = f.score != null
    ? `<span class="face-score">${Math.round(f.score * 100)}%</span>` : '';
  return `
    <div class="face-card selectable-face thumb-loading${isSelected ? ' selected' : ''}" data-face="${f.face_id}" title="${esc(f.photo_path)}">
      ${thumbImg(`/api/admin/faces/${f.face_id}/crop`)}
      ${score}
    </div>`;
}

function matchedFaceListItem(f, isSelected) {
  const score = f.score != null ? `${Math.round(f.score * 100)}%` : '—';
  return `
    <div class="photo-list-item selectable-face${isSelected ? ' selected' : ''}" data-face="${f.face_id}" title="${esc(f.photo_path)}">
      <input type="checkbox" ${isSelected ? 'checked' : ''}>
      <div class="photo-list-thumb thumb-loading">${thumbImg(`/api/admin/faces/${f.face_id}/crop`)}</div>
      <span class="photo-list-name">${esc(f.photo_path)}</span>
      <div class="photo-list-meta"><span>${score}</span></div>
    </div>`;
}

function setAllMatchedSelected(on) {
  document.querySelectorAll('#matched-content .selectable-face').forEach(card => {
    const id = Number(card.dataset.face);
    const cb = card.querySelector('input[type=checkbox]');
    if (on) { _matchedSelected.add(id); card.classList.add('selected'); if (cb) cb.checked = true; }
    else    { _matchedSelected.delete(id); card.classList.remove('selected'); if (cb) cb.checked = false; }
  });
  updateMatchedToolbar();
}

function updateMatchedToolbar() {
  const n = _matchedSelected.size;
  const nText = n.toLocaleString();
  const confirmBtn = document.getElementById('btn-confirm-selected');
  confirmBtn.disabled = n === 0;
  confirmBtn.textContent = n ? `선택 확정 (${nText})` : '선택 확정';
  const ignoreBtn = document.getElementById('btn-ignore-selected');
  ignoreBtn.disabled = n === 0;
  ignoreBtn.textContent = n ? `선택 무시 (${nText})` : '선택 무시';
  const reassignBtn = document.getElementById('btn-reassign-selected');
  reassignBtn.disabled = n === 0 || !document.getElementById('reassign-person').options.length;
  reassignBtn.textContent = n ? `다른 인물로 지정 (${nText})` : '다른 인물로 지정';
}

async function confirmSelected(personId) {
  const ids = [..._matchedSelected];
  if (!ids.length) return;
  try {
    await api.post('/api/admin/faces/batch-label', { face_ids: ids, person_id: Number(personId) });
    renderAdminPersonDetail(personId);
  } catch (e) { alert(e.message); }
}

async function ignoreSelected(personId) {
  const ids = [..._matchedSelected];
  if (!ids.length) return;
  if (!confirm(`선택한 ${ids.length.toLocaleString()}개 얼굴을 '등록 인물 아님'으로 무시 처리할까요?`)) return;
  try {
    await api.post('/api/admin/faces/batch-label', { face_ids: ids, person_id: null });
    renderAdminPersonDetail(personId);
  } catch (e) { alert(e.message); }
}

async function reassignSelected(personId) {
  const ids = [..._matchedSelected];
  if (!ids.length) return;
  const select = document.getElementById('reassign-person');
  const targetId = Number(select.value);
  if (!targetId) return;
  const targetName = select.options[select.selectedIndex].textContent;
  if (!confirm(`선택한 ${ids.length.toLocaleString()}개 얼굴을 '${targetName}' 인물로 확정 지정할까요?`)) return;
  try {
    await api.post('/api/admin/faces/batch-label', { face_ids: ids, person_id: targetId });
    renderAdminPersonDetail(personId);
  } catch (e) { alert(e.message); }
}

async function confirmByThreshold(personId) {
  const pct = Number(document.getElementById('confirm-threshold').value);
  if (!Number.isFinite(pct) || pct < 0 || pct > 100) { alert('0~100 사이 값을 입력하세요'); return; }
  try {
    const r = await api.post(`/api/admin/people/${personId}/confirm-matched`, { min_score: pct / 100 });
    alert(`${r.count.toLocaleString()}장을 확정했습니다.`);
    if (r.count > 0) renderAdminPersonDetail(personId);
  } catch (e) { alert(e.message); }
}

// ── 확정 얼굴: 목록 + 확정 해제 (개별/일괄) ─────────────────────────────

// 정렬·검색 변경 — 첫 페이지부터 다시 로드(선택은 보이지 않게 될 수 있어 해제)
function reloadLabeledFaces(personId) {
  _labeledOffset = 0;
  _labeledSelected.clear();
  document.getElementById('labeled-content').innerHTML = '<div class="loading"></div>';
  document.getElementById('btn-labeled-more').style.display = 'none';
  loadLabeledFaces(personId);
}

let _labeledLoadSeq = 0;

async function loadLabeledFaces(personId, { append = false } = {}) {
  const moreBtn = document.getElementById('btn-labeled-more');
  const seq = ++_labeledLoadSeq;
  const params = new URLSearchParams({
    source: 'labeled', limit: LABELED_PAGE_SIZE, offset: _labeledOffset, sort: _labeledSort,
  });
  if (_labeledQuery) params.set('q', _labeledQuery);
  try {
    const { faces } = await api.get(`/api/admin/people/${personId}/faces?${params}`);
    if (!document.getElementById('labeled-content')) return; // 페이지 이탈
    if (seq !== _labeledLoadSeq) return; // 정렬·검색이 그 사이 바뀜 — 오래된 응답 폐기

    if (!append) _labeledFaces = [];
    _labeledFaces.push(...faces);

    renderLabeledContent(personId);
    moreBtn.style.display = faces.length === LABELED_PAGE_SIZE ? '' : 'none';
  } catch (e) {
    document.getElementById('labeled-content').innerHTML = `<div class="alert alert-error">${esc(e.message)}</div>`;
  }
}

function renderLabeledContent(personId) {
  const el = document.getElementById('labeled-content');
  if (!el) return;
  if (!_labeledFaces.length) {
    el.innerHTML = _labeledQuery
      ? '<p class="text-muted">검색어와 일치하는 확정 얼굴이 없습니다.</p>'
      : '<p class="text-muted">확정된 얼굴이 없습니다. 미분류 얼굴에서 지정하세요.</p>';
    updateLabeledToolbar();
    return;
  }
  el.innerHTML = _viewMode === 'list'
    ? `<div class="photo-list" id="labeled-grid"></div>`
    : `<div class="face-grid" id="labeled-grid"></div>`;
  const grid = document.getElementById('labeled-grid');
  const renderFn = _viewMode === 'list' ? labeledFaceListItem : labeledFaceCard;
  grid.innerHTML = _labeledFaces.map((f, i) => renderFn(f, i, _labeledSelected.has(f.face_id))).join('');
  grid.querySelectorAll('[data-face]').forEach(card => {
    const faceId = Number(card.dataset.face);
    card.addEventListener('click', (e) => {
      if (e.target.closest('[data-act="undo"]') || e.target.closest('[data-act="set-cover"]')) return;
      if (e.target.matches('input[type=checkbox]')) {
        if (_labeledSelected.has(faceId)) { _labeledSelected.delete(faceId); card.classList.remove('selected'); }
        else                              { _labeledSelected.add(faceId);    card.classList.add('selected'); }
        updateLabeledToolbar();
        return;
      }
      openLightbox(_labeledFaces.map(f => f.photo_path), Number(card.dataset.idx));
    });
    card.querySelector('[data-act="undo"]').addEventListener('click', async (e) => {
      e.stopPropagation();
      try { await api.delete(`/api/admin/faces/${faceId}/label`); } catch (err) { alert(err.message); return; }
      renderAdminPersonDetail(personId);
    });
    const coverBtn = card.querySelector('[data-act="set-cover"]');
    if (coverBtn) {
      coverBtn.addEventListener('click', async (e) => {
        e.stopPropagation();
        try { await api.put(`/api/admin/people/${personId}/cover`, { face_id: faceId }); } catch (err) { alert(err.message); return; }
        _coverFaceId = faceId;
        renderLabeledContent(personId);
      });
    }
  });
  updateLabeledToolbar();
}

function labeledFaceCard(f, idx) {
  const isCover = f.face_id === _coverFaceId;
  return `
    <div class="face-card thumb-loading" data-face="${f.face_id}" data-idx="${idx}" title="${esc(f.photo_path)}">
      ${thumbImg(`/api/admin/faces/${f.face_id}/crop`)}
      ${isCover ? '<span class="cover-badge">커버</span>' : ''}
      <div class="face-actions">
        ${isCover ? '' : '<button class="btn btn-sm btn-ghost" data-act="set-cover" title="커버로 설정">★</button>'}
        <button class="btn btn-sm btn-ghost" data-act="undo" title="확정 해제">↩</button>
      </div>
    </div>`;
}

function labeledFaceListItem(f, idx, isSelected) {
  const isCover = f.face_id === _coverFaceId;
  return `
    <div class="photo-list-item${isSelected ? ' selected' : ''}" data-face="${f.face_id}" data-idx="${idx}" title="${esc(f.photo_path)}">
      <input type="checkbox" ${isSelected ? 'checked' : ''}>
      <div class="photo-list-thumb thumb-loading">${thumbImg(`/api/admin/faces/${f.face_id}/crop`)}</div>
      <span class="photo-list-name">${esc(f.photo_path)}</span>
      <div class="photo-list-meta"><span>${isCover ? '확정 · 커버' : '확정'}</span></div>
      <div class="photo-list-actions">
        ${isCover ? '' : '<button class="btn btn-sm btn-ghost" data-act="set-cover" title="커버로 설정">★</button>'}
        <button class="btn btn-sm btn-ghost" data-act="undo" title="확정 해제">↩</button>
      </div>
    </div>`;
}

function updateLabeledToolbar() {
  const btn = document.getElementById('btn-labeled-unlabel-selected');
  if (!btn) return;
  const n = _labeledSelected.size;
  btn.disabled = n === 0;
  btn.textContent = n ? `선택 확정 해제 (${n.toLocaleString()})` : '선택 확정 해제';
}

async function unlabelSelectedLabeled(personId) {
  const ids = [..._labeledSelected];
  if (!ids.length) return;
  if (!confirm(`선택한 ${ids.length.toLocaleString()}개 얼굴의 확정을 해제할까요?`)) return;
  try {
    await api.post('/api/admin/faces/batch-unlabel', { face_ids: ids });
    renderAdminPersonDetail(personId);
  } catch (e) { alert(e.message); }
}

// ── 무시 얼굴 재검토: 인물 1명 기준 job 큐잉 + 후보 확정/숨기기 ──────────

function stopReviewPoll() {
  if (_reviewPollTimer) { clearInterval(_reviewPollTimer); _reviewPollTimer = null; }
}

async function initReview(personId, pollToken) {
  let status;
  try {
    status = await api.get(`/api/admin/people/${personId}/review-ignored-status`);
  } catch (e) {
    setReviewStatusLine(e.message);
    return;
  }
  const job = status.job;
  if (job && (job.status === 'pending' || job.status === 'running')) {
    setReviewStatusLine(job.status === 'running' ? '재검토 실행 중…' : '재검토 대기 중…');
    startReviewPoll(personId, pollToken);
    return;
  }
  await loadReviewCandidates(personId);
}

async function startReview(personId) {
  const btn = document.getElementById('btn-review-ignored');
  btn.disabled = true;
  try {
    const r = await api.post('/api/admin/ai/jobs', { type: 'review_ignored', target_person_id: Number(personId) });
    setReviewStatusLine(r.duplicated ? '이미 재검토가 진행 중입니다…' : '재검토를 요청했습니다…');
    startReviewPoll(personId, _reviewPollToken);
  } catch (e) {
    alert(e.message);
    btn.disabled = false;
  }
}

function startReviewPoll(personId, pollToken) {
  stopReviewPoll();
  _reviewPollTimer = setInterval(async () => {
    // pollToken 불일치 = 같은 라우트에서 다른 인물로 이동, 버튼 부재 = 인물 상세를
    // 완전히 벗어남(둘 다 이 페이지 전용 정적 마크업이라 다른 페이지엔 없음).
    if (pollToken !== _reviewPollToken || !document.getElementById('btn-review-ignored')) {
      stopReviewPoll();
      return;
    }
    let status;
    try {
      status = await api.get(`/api/admin/people/${personId}/review-ignored-status`);
    } catch {
      return; // 일시적 오류는 다음 폴링에서 재시도
    }
    if (pollToken !== _reviewPollToken || !document.getElementById('btn-review-ignored')) {
      stopReviewPoll();
      return;
    }
    const job = status.job;
    if (!job || job.status === 'done' || job.status === 'error') {
      stopReviewPoll();
      const btn = document.getElementById('btn-review-ignored');
      if (btn) btn.disabled = false;
      if (job && job.status === 'error') {
        setReviewStatusLine('재검토 중 오류가 발생했습니다.');
        return;
      }
      await loadReviewCandidates(personId);
      return;
    }
    setReviewStatusLine(job.status === 'running' ? '재검토 실행 중…' : '재검토 대기 중…');
  }, REVIEW_POLL_INTERVAL);
}

function setReviewStatusLine(text) {
  const el = document.getElementById('review-status-line');
  if (el) el.textContent = text;
}

async function loadReviewCandidates(personId) {
  const el = document.getElementById('review-content');
  try {
    const { candidates, reviewed_at } = await api.get(`/api/admin/people/${personId}/ignored-candidates`);
    _reviewCandidates = candidates;
    _reviewDismissed = new Set();
    setReviewStatusLine(reviewed_at
      // SQLite CURRENT_TIMESTAMP는 "YYYY-MM-DD HH:MM:SS"(UTC, 공백 구분) — 'T'+'Z'로
      // 바꿔줘야 Date가 로컬시간이 아닌 UTC로 해석해 시간이 표시된다.
      ? `마지막 재검토: ${new Date(reviewed_at.replace(' ', 'T') + 'Z').toLocaleString('ko-KR')}`
      : '아직 재검토한 적이 없습니다.');
    renderReviewContent(personId);
  } catch (e) {
    if (el) el.innerHTML = `<div class="alert alert-error">${esc(e.message)}</div>`;
  }
}

function renderReviewContent(personId) {
  const el = document.getElementById('review-content');
  if (!el) return;
  const visible = _reviewCandidates.filter(c => !_reviewDismissed.has(c.face_id));
  if (!visible.length) {
    el.innerHTML = '<p class="text-muted">찾은 후보가 없습니다.</p>';
    return;
  }
  el.innerHTML = `<div class="face-grid" id="review-grid"></div>`;
  const grid = document.getElementById('review-grid');
  grid.innerHTML = visible.map(reviewCandidateCard).join('');
  grid.querySelectorAll('[data-face]').forEach(card => {
    const faceId = Number(card.dataset.face);
    card.querySelector('[data-act="confirm"]').addEventListener('click', async (e) => {
      e.stopPropagation();
      try {
        await api.post('/api/admin/faces/batch-label', { face_ids: [faceId], person_id: Number(personId) });
        renderAdminPersonDetail(personId);
      } catch (err) { alert(err.message); }
    });
    card.querySelector('[data-act="dismiss"]').addEventListener('click', (e) => {
      e.stopPropagation();
      _reviewDismissed.add(faceId);
      renderReviewContent(personId);
    });
  });
}

function reviewCandidateCard(c) {
  return `
    <div class="face-card thumb-loading" data-face="${c.face_id}" title="${esc(c.photo_path)}">
      ${thumbImg(`/api/admin/faces/${c.face_id}/crop`)}
      <span class="face-score">${Math.round(c.score * 100)}%</span>
      <div class="face-actions">
        <button class="btn btn-sm btn-primary" data-act="confirm" title="확정">✓</button>
        <button class="btn btn-sm btn-ghost" data-act="dismiss" title="숨기기">✕</button>
      </div>
    </div>`;
}
