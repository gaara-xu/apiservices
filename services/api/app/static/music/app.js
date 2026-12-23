'use strict';

/* 声轨音乐前端：纯音频流播放、50免登录源、110曲库模糊搜歌名/歌词、本机临时播放、歌单与纯歌词播放页 */
const API = '/api/v1/music';
const AUDIO_EXTS = new Set(['mp3', 'flac', 'wav', 'm4a', 'aac', 'ogg', 'opus', 'wma']);
const VIDEO_EXTS = new Set(['mp4', 'mkv', 'avi', 'mov', 'wmv', 'flv', 'webm', 'm4v', 'ts', 'm3u8']);
const PLAY_MODES = [
  { id: 'list_loop', label: '列表循环' },
  { id: 'sequence', label: '顺序播放' },
  { id: 'single_loop', label: '单曲循环' },
  { id: 'shuffle', label: '随机播放' },
];

const $ = (sel) => document.querySelector(sel);
const audio = $('#audio');

const state = {
  view: 'online',                // online | library | local | playlist
  activePlaylistId: null,
  searchMode: 'song',            // song | lyric
  sourcesMeta: { groups: [], sources: [], max_per_search: 10, default_sources: [] },
  selectedSources: [],
  charts: [],
  chartsUpdatedAt: '',
  onlineSearchActive: false,
  onlineTracks: [],
  lyricCandidates: [],
  libraryTracks: [],
  playlistTracks: [],
  playlists: [],
  localTracks: [],               // 本机临时音乐 {key, title, artist, file, ext, size_bytes, audioUrl, lyricText, rawFile, rawLrcFile}
  queue: [],                     // 统一播放队列项
  queueIndex: -1,
  shuffleOrder: [],
  shufflePos: -1,
  playMode: localStorage.getItem('music_play_mode') || 'list_loop',
  volume: Number(localStorage.getItem('music_volume') ?? '0.8'),
  muted: false,
  currentTrack: null,
  rawLyricText: '',
  lyricOffsetSec: 0,
  lyricLines: [],
  activeLyricIdx: -1,
  lyricLoading: false,
  lyricFetchFailedKeys: new Set(),
  searchES: null,
  dlCount: 0,
  activeUpgradeCount: 0,
  downloadQueueItems: [],
  downloadFilter: 'all',
  upgradePollTimer: null,
  seenUpgradedJobs: new Set(),
  upgradeJobs: [],
  libraryQueryTimer: null,
  pendingSeekSec: null,
  editingPlaylistId: null,
  pickingTrackForPlaylist: null,
  pickingRemoteTarget: null,
  pickingRemoteFavorite: false,
  pickingPlaylistIds: new Set(),
  reopenCollectAfterCreate: false,
  ctxRowEl: null,
  selectedKey: null,
  editingTrackInfo: null,
  editingTrackFavorite: false,
  editingTrackPlaylistIds: new Set(),
  libraryFavOnly: false,
  editingLyricTrack: null,
  replacingTrack: null,
};

/**
 * 转义 HTML 特殊字符，防止曲名或歌词注入标签。
 */
function esc(val) {
  return String(val ?? '').replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[c]));
}

/**
 * 显示底部轻提示消息（不使用浏览器原生 alert）。
 */
let toastTimer = null;
function showToast(msg) {
  const el = $('#toast');
  el.textContent = msg;
  el.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove('show'), 2800);
}

/**
 * 通用后端 JSON 接口请求封装，统一提取中文错误信息。
 */
async function apiFetch(path, options = {}) {
  const resp = await fetch(API + path, { cache: 'no-store', ...options });
  const ct = resp.headers.get('content-type') || '';
  const data = ct.includes('application/json') ? await resp.json() : await resp.text();
  if (!resp.ok) {
    const detail = typeof data === 'object' && data ? (data.detail || data.error || JSON.stringify(data)) : String(data || resp.status);
    throw new Error(detail || `请求失败 (${resp.status})`);
  }
  return data;
}

/**
 * 使用项目自定义深色 dialog 弹窗确认操作（支持回车 Enter 直接确认、Esc 取消，绝不调用原生 confirm）。
 */
function confirmDialog(title, text) {
  const dlg = $('#confirmDialog');
  if (dlg.open) return Promise.resolve(false);
  $('#confirmTitle').textContent = title;
  $('#confirmText').textContent = text;
  return new Promise((resolve) => {
    let settled = false;
    const onKeyDown = (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        e.stopPropagation();
        finish(true);
      } else if (e.key === 'Escape') {
        e.preventDefault();
        e.stopPropagation();
        finish(false);
      }
    };
    const finish = (ok) => {
      if (settled) return;
      settled = true;
      document.removeEventListener('keydown', onKeyDown, true);
      dlg.oncancel = null;
      dlg.onclick = null;
      if (dlg.open) dlg.close();
      resolve(ok);
    };
    $('#confirmCancelBtn').onclick = () => finish(false);
    $('#confirmOkBtn').onclick = () => finish(true);
    dlg.oncancel = (e) => { e.preventDefault(); finish(false); };
    dlg.onclick = (e) => {
      if (e.target === dlg) {
        const rect = dlg.getBoundingClientRect();
        if (e.clientX < rect.left || e.clientX > rect.right || e.clientY < rect.top || e.clientY > rect.bottom) finish(false);
      }
    };
    document.addEventListener('keydown', onKeyDown, true);
    dlg.showModal();
    $('#confirmOkBtn').focus();
  });
}

/**
 * 格式化秒数为 m:ss 时间字符串。
 */
function fmtTime(sec) {
  if (!Number.isFinite(sec) || sec < 0) return '0:00';
  const s = Math.floor(sec);
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
}

/**
 * 格式化字节大小为 MB 可读文本。
 */
function fmtBytes(bytes) {
  const n = Number(bytes || 0);
  if (!n) return '';
  if (n < 1048576) return `${(n / 1024).toFixed(0)} KB`;
  return `${(n / 1048576).toFixed(1)} MB`;
}

/**
 * 解析 LRC 同步歌词（或纯文本歌词）为按时间升序排列的行数组，完整应用标准 [offset:±ms] 偏移。
 */
function parseLRC(raw) {
  if (!raw) return [];
  const timed = [];
  const plain = [];
  let offsetSec = 0;
  let seq = 0;
  const timeRe = /\[(?:(\d{1,2}):)?(\d{1,2}):(\d{2})(?:[.:](\d{1,3}))?\]/g;
  const offsetRe = /^\[offset:\s*([+-]?\d+)\s*\]$/i;
  const metaRe = /^\[(ti|ar|al|by|offset|re|ve|ver|id|hash|total|sign|qq|language|kana):.*\]$/i;
  for (const lineRaw of String(raw).replace(/\r\n?/g, '\n').split('\n')) {
    const line = lineRaw.replace(/^[\ufeff\u200b]+/, '').trim();
    if (!line) continue;
    const offMatch = line.match(offsetRe);
    if (offMatch) {
      const ms = Number(offMatch[1]);
      if (Number.isFinite(ms)) offsetSec = ms / 1000;
      continue;
    }
    if (metaRe.test(line)) continue;
    const matches = [...line.matchAll(timeRe)];
    const text = line.replace(timeRe, '').trim();
    if (!text) continue;
    if (matches.length) {
      for (const m of matches) {
        const hh = Number(m[1] || 0);
        const mm = Number(m[2] || 0);
        const ss = Number(m[3] || 0);
        const frac = m[4] ? Number(`0.${m[4]}`) : 0;
        timed.push({ time: hh * 3600 + mm * 60 + ss + frac, seq: seq++, text });
      }
    } else {
      plain.push({ time: null, text });
    }
  }
  if (timed.length) {
    return timed
      .map((item) => ({ time: Math.max(0, item.time - offsetSec), seq: item.seq, text: item.text }))
      .sort((a, b) => (a.time - b.time) || (a.seq - b.seq))
      .map(({ time, text }) => ({ time, text }));
  }
  return plain;
}

/**
 * 将 LRC 原文中的所有时间戳按指定秒数（正值提前、负值延后）平移并合并旧 [offset] 标签，返回标准 LRC 文本。
 */
function shiftLrcTimestamps(raw, advanceSec) {
  if (!raw) return '';
  const timeRe = /\[(?:(\d{1,2}):)?(\d{1,2}):(\d{2})(?:[.:](\d{1,3}))?\]/g;
  const offsetRe = /^\[offset:\s*([+-]?\d+)\s*\]$/i;
  let existingOffsetSec = 0;
  const lines = String(raw).replace(/\r\n?/g, '\n').split('\n');
  for (const lineRaw of lines) {
    const off = lineRaw.replace(/^[\ufeff\u200b]+/, '').trim().match(offsetRe);
    if (off && Number.isFinite(Number(off[1]))) {
      existingOffsetSec = Number(off[1]) / 1000;
    }
  }
  const totalAdvance = existingOffsetSec + (Number(advanceSec) || 0);
  const formatTag = (sec) => {
    const clamped = Math.max(0, sec);
    const totalCs = Math.round(clamped * 100);
    const mm = Math.floor(totalCs / 6000);
    const ss = Math.floor((totalCs % 6000) / 100);
    const cs = totalCs % 100;
    return `[${String(mm).padStart(2, '0')}:${String(ss).padStart(2, '0')}.${String(cs).padStart(2, '0')}]`;
  };
  const out = [];
  for (const lineRaw of lines) {
    const cleaned = lineRaw.replace(/^[\ufeff\u200b]+/, '');
    if (offsetRe.test(cleaned.trim())) continue;
    const shifted = cleaned.replace(timeRe, (_, h, m, s, frac) => {
      const sec = Number(h || 0) * 3600 + Number(m || 0) * 60 + Number(s || 0) + (frac ? Number(`0.${frac}`) : 0);
      return formatTag(sec - totalAdvance);
    });
    out.push(shifted);
  }
  return out.join('\n').trim();
}

/**
 * 将曲目转换为播放器统一队列对象。
 */
function toPlayableTrack(kind, item) {
  if (kind === 'online') {
    return {
      key: `online:${item.token}`,
      kind: 'online',
      token: item.token,
      title: item.song_name,
      artist: item.singers || '未知艺人',
      album: item.album || '',
      source: item.source_label || item.source || '在线',
      ext: item.ext || '',
      lossless: !!item.lossless,
      audioUrl: item.stream_url,
      lyricUrl: item.lyric_url,
      raw: item,
    };
  }
  if (kind === 'chart') {
    return {
      key: `chart:${item.chart_id}:${item.item_id}`,
      kind: 'chart',
      chart_id: item.chart_id,
      item_id: item.item_id,
      title: item.song_name,
      artist: item.singers || '未知艺人',
      album: item.album || '',
      source: `${item.platform_label || '榜单'}·低音质试听`,
      ext: 'mp3',
      lossless: false,
      audioUrl: item.preview_url,
      lyricUrl: item.lyric_url,
      raw: item,
    };
  }
  if (kind === 'library') {
    return {
      key: `library:${item.id}`,
      kind: 'library',
      id: item.id,
      title: item.title,
      artist: item.artist || '未知艺人',
      album: item.album || '',
      source: item.source || '本地曲库',
      ext: item.ext || '',
      lossless: !!item.lossless,
      audioUrl: item.audio_url,
      lyricUrl: item.lyric_url,
      raw: item,
    };
  }
  return {
    key: item.key,
    kind: 'local',
    title: item.title,
    artist: item.artist || '本机文件',
    album: '本机临时播放',
    source: '本机临时',
    ext: item.ext || '',
    lossless: ['flac', 'wav', 'alac', 'ape'].includes(item.ext),
    audioUrl: item.audioUrl,
    lyricText: item.lyricText || '',
    raw: item,
  };
}

/* =========================================================================
 * 播放引擎、四种播放模式与纯歌词同步视图
 * ========================================================================= */

/**
 * 更新播放模式按钮文案、向上弹出菜单选中状态并持久化至 localStorage。
 */
function renderPlayMode() {
  const mode = PLAY_MODES.find((m) => m.id === state.playMode) || PLAY_MODES[0];
  state.playMode = mode.id;
  localStorage.setItem('music_play_mode', mode.id);
  $('#modeBtn').textContent = mode.label;
  $('#modeBtn').classList.toggle('active', mode.id !== 'sequence');
  document.querySelectorAll('#playModeMenu .mode-option').forEach((opt) => {
    const selected = opt.dataset.playMode === mode.id;
    opt.classList.toggle('selected', selected);
    opt.setAttribute('aria-checked', selected ? 'true' : 'false');
    const chk = opt.querySelector('.mode-check');
    if (chk) chk.textContent = selected ? '✓' : '';
  });
}

/**
 * 展开或收起播放模式向上弹出选择列表。
 */
function togglePlayModeMenu(forceOpen = null) {
  const menu = $('#playModeMenu');
  const btn = $('#modeBtn');
  if (!menu || !btn) return;
  const nextOpen = forceOpen === null ? menu.hidden : !!forceOpen;
  menu.hidden = !nextOpen;
  btn.setAttribute('aria-expanded', nextOpen ? 'true' : 'false');
}

/**
 * 收起播放模式向上弹出选择列表。
 */
function closePlayModeMenu() {
  togglePlayModeMenu(false);
}

/**
 * 直接切换为指定播放模式并收起小列表。
 */
function selectPlayMode(modeId) {
  const target = PLAY_MODES.find((m) => m.id === modeId);
  if (!target) return;
  state.playMode = target.id;
  renderPlayMode();
  if (state.playMode === 'shuffle') rebuildShuffleOrder(state.queueIndex);
  closePlayModeMenu();
  showToast(`播放模式：${target.label}`);
}

/**
 * 生成 Fisher-Yates 随机洗牌索引表，并把当前曲目放到随机序列起点避免重复。
 */
function rebuildShuffleOrder(anchorIndex) {
  const arr = state.queue.map((_, i) => i).filter((i) => i !== anchorIndex);
  for (let i = arr.length - 1; i > 0; i--) {
    const j = Math.floor(Math.random() * (i + 1));
    [arr[i], arr[j]] = [arr[j], arr[i]];
  }
  if (anchorIndex >= 0 && anchorIndex < state.queue.length) {
    arr.unshift(anchorIndex);
    state.shufflePos = 0;
  } else {
    state.shufflePos = -1;
  }
  state.shuffleOrder = arr;
}

/**
 * 替换或定位当前播放队列并立即播放指定曲目（支持从指定秒数起播）。
 */
function playFromList(playableList, index, seekSec = null) {
  if (!playableList.length || index < 0 || index >= playableList.length) return;
  state.queue = playableList.slice();
  state.queueIndex = index;
  rebuildShuffleOrder(index);
  renderQueueDrawer();
  loadAndPlayTrack(state.queue[index], seekSec);
}

/**
 * 将单曲插入当前队列末尾（去重）并更新队列抽屉。
 */
function appendToQueue(track) {
  const exists = state.queue.findIndex((t) => t.key === track.key);
  if (exists >= 0) {
    showToast('已在播放队列中');
    return;
  }
  state.queue.push(track);
  rebuildShuffleOrder(state.queueIndex);
  renderQueueDrawer();
  showToast(`已加入队列：${track.title}`);
}

/**
 * 加载音频流、拉取同步歌词并更新底部控制栏、纯歌词页与系统 Media Session。
 */
async function loadAndPlayTrack(track, seekSec = null) {
  state.currentTrack = track;
  state.pendingSeekSec = Number.isFinite(seekSec) ? Math.max(0, seekSec) : null;
  audio.src = track.audioUrl;
  audio.load();
  audio.play().catch(() => showToast('播放启动失败，请点击播放按钮重试'));

  $('#npTitle').textContent = track.title;
  $('#npArtist').textContent = track.artist || '未知艺人';
  $('#stageTitle').textContent = track.title;
  $('#stageArtist').textContent = track.artist || '未知艺人';

  const badges = [];
  if (track.album) badges.push(`<span class="tag">${esc(track.album)}</span>`);
  if (track.ext) badges.push(`<span class="tag ${track.lossless ? 'lossless' : ''}">${esc(track.ext.toUpperCase())}</span>`);
  if (track.source) badges.push(`<span class="tag">${esc(track.source)}</span>`);
  $('#stageMeta').innerHTML = badges.join('');

  $('#stageAddPlaylistBtn').hidden = track.kind !== 'library';
  $('#stageEditInfoBtn').hidden = track.kind !== 'library';
  $('#stageDownloadBtn').hidden = track.kind !== 'online' && track.kind !== 'chart';
  $('#stageFetchLyricBtn').hidden = track.kind !== 'library';
  $('#stageFetchLyricBtn').textContent = track.raw?.has_lyric ? '重新匹配歌词' : '在线补歌词';
  $('#stageEditLyricBtn').hidden = track.kind !== 'library';

  if (track.kind === 'chart') {
    showToast(`正在准备低音质试听：${track.title}`);
  }
  highlightPlayingRow();
  renderQueueDrawer();
  updateMediaSession(track);
  if (track.kind === 'library' && track.id) {
    apiFetch(`/library/${track.id}/play`, { method: 'POST' }).then((stat) => {
      if (track.raw) {
        track.raw.play_count = stat.play_count;
        track.raw.last_played_at = stat.last_played_at;
      }
      if (stat.upgrade_state === 'queued' || stat.upgrade_state === 'running') {
        refreshDownloadQueues(true);
      }
    }).catch(() => {});
  }
  renderBottomLyricBar(-1);
  await loadLyricsForTrack(track);
}

/**
 * 按当前播放模式切换上一首或下一首曲目。
 */
function stepTrack(dir, fromEnded = false) {
  if (!state.queue.length) return;
  if (fromEnded && state.playMode === 'single_loop') {
    audio.currentTime = 0;
    audio.play().catch(() => {});
    return;
  }
  if (state.playMode === 'shuffle') {
    if (state.shuffleOrder.length !== state.queue.length) rebuildShuffleOrder(state.queueIndex);
    let nextPos = state.shufflePos + dir;
    if (nextPos >= state.shuffleOrder.length) {
      rebuildShuffleOrder(-1);
      nextPos = 0;
    } else if (nextPos < 0) {
      nextPos = state.shuffleOrder.length - 1;
    }
    state.shufflePos = nextPos;
    state.queueIndex = state.shuffleOrder[nextPos];
    loadAndPlayTrack(state.queue[state.queueIndex]);
    return;
  }
  let nextIdx = state.queueIndex + dir;
  if (nextIdx >= state.queue.length) {
    if (state.playMode === 'sequence' && fromEnded) {
      showToast('已播放至列表末尾');
      return;
    }
    nextIdx = 0;
  } else if (nextIdx < 0) {
    nextIdx = state.queue.length - 1;
  }
  state.queueIndex = nextIdx;
  loadAndPlayTrack(state.queue[nextIdx]);
}

/**
 * 更新页面最下方常驻双行实时歌词条（播放歌曲时展示最近两句同步歌词）。
 */
function renderBottomLyricBar(activeIdx = state.activeLyricIdx) {
  const bar = $('#bottomLyricBar');
  const el1 = $('#bottomLyric1');
  const el2 = $('#bottomLyric2');
  if (!bar || !el1 || !el2) return;

  const track = state.currentTrack;
  if (!track) {
    bar.hidden = true;
    document.body.classList.remove('has-bottom-lyric');
    el1.textContent = '';
    el2.textContent = '';
    return;
  }
  bar.hidden = false;
  document.body.classList.add('has-bottom-lyric');
  el1.classList.remove('active');
  el2.classList.remove('active');

  if (state.lyricLoading) {
    el1.textContent = '正在自动匹配歌词…';
    el2.textContent = `${track.title}${track.artist ? ' · ' + track.artist : ''}`;
    return;
  }
  const lines = state.lyricLines || [];
  if (!lines.length) {
    el1.textContent = `暂无歌词 · ${track.title}`;
    el2.textContent = track.artist || '';
    return;
  }

  // 无时间轴纯文本歌词：展示前两句
  if (lines[0].time === null) {
    el1.textContent = lines[0]?.text || '';
    el2.textContent = lines[1]?.text || '';
    el1.classList.add('active');
    return;
  }

  // 有时间轴 LRC：前奏期显示第 1、2 句；播放中始终显示当前句 + 下一句；末句时显示上一句 + 高亮末句
  if (activeIdx < 0) {
    el1.textContent = lines[0]?.text || '';
    el2.textContent = lines[1]?.text || '';
    return;
  }
  if (activeIdx < lines.length - 1) {
    el1.textContent = lines[activeIdx]?.text || '';
    el2.textContent = lines[activeIdx + 1]?.text || '';
    el1.classList.add('active');
  } else if (lines.length >= 2) {
    el1.textContent = lines[activeIdx - 1]?.text || '';
    el2.textContent = lines[activeIdx]?.text || '';
    el2.classList.add('active');
  } else {
    el1.textContent = lines[activeIdx]?.text || '';
    el2.textContent = '';
    el1.classList.add('active');
  }
}

/**
 * 刷新纯歌词页顶部的歌词时间微调工具条文案与保存按钮可见性。
 */
function updateLyricSyncUI() {
  const bar = $('#lyricSyncBar');
  const label = $('#lyricOffsetLabel');
  const saveBtn = $('#lyricOffsetSaveBtn');
  if (!bar || !label || !saveBtn) return;
  const hasTimed = state.lyricLines.length > 0 && state.lyricLines[0].time !== null;
  bar.hidden = !hasTimed;
  if (!hasTimed) return;
  const off = Math.round((state.lyricOffsetSec || 0) * 10) / 10;
  if (Math.abs(off) < 0.05) {
    label.textContent = '同步 0.0s';
  } else if (off > 0) {
    label.textContent = `已提前 ${off.toFixed(1)}s`;
  } else {
    label.textContent = `已延后 ${Math.abs(off).toFixed(1)}s`;
  }
  const canSave = state.currentTrack?.kind === 'library' && Math.abs(off) >= 0.05;
  saveBtn.hidden = !canSave;
}

/**
 * 实时调整当前歌词同步偏移（deltaSec > 0 歌词提前，< 0 歌词延后，传入 null 归零）。
 */
function adjustLyricOffset(deltaSec) {
  if (!state.lyricLines.length || state.lyricLines[0].time === null) return;
  if (deltaSec === null) {
    state.lyricOffsetSec = 0;
  } else {
    state.lyricOffsetSec = Math.round(((state.lyricOffsetSec || 0) + deltaSec) * 10) / 10;
  }
  updateLyricSyncUI();
  syncActiveLyric(audio.currentTime || 0, true);
}

/**
 * 将当前调整好的歌词偏移量永久写入本地 .lrc 文件并同步重建索引。
 */
async function saveLyricOffsetToServer() {
  const track = state.currentTrack;
  if (!track || track.kind !== 'library' || !track.id || !state.rawLyricText) return;
  const off = Math.round((state.lyricOffsetSec || 0) * 10) / 10;
  if (Math.abs(off) < 0.05) return;
  const shifted = shiftLrcTimestamps(state.rawLyricText, off);
  const saveBtn = $('#lyricOffsetSaveBtn');
  if (saveBtn) saveBtn.disabled = true;
  try {
    await apiFetch(`/library/${track.id}/lyric`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ lyric: shifted }),
    });
    state.rawLyricText = shifted;
    state.lyricOffsetSec = 0;
    state.lyricLines = parseLRC(shifted);
    const box = $('#stageLyrics');
    box.innerHTML = '';
    state.lyricLines.forEach((line, idx) => {
      const div = document.createElement('div');
      div.className = 'lrc-line';
      div.dataset.idx = String(idx);
      div.textContent = line.text;
      if (line.time !== null) {
        div.title = `点击跳至 ${fmtTime(line.time)}`;
        div.onclick = () => {
          if (Number.isFinite(audio.duration)) audio.currentTime = Math.max(0, line.time - (state.lyricOffsetSec || 0));
        };
      }
      box.appendChild(div);
    });
    updateLyricSyncUI();
    syncActiveLyric(audio.currentTime || 0, true);
    showToast(`已将歌词偏移（${off > 0 ? '提前' : '延后'} ${Math.abs(off).toFixed(1)}s）永久保存到 .lrc`);
  } catch (err) {
    showToast('保存歌词偏移失败：' + err.message);
  } finally {
    if (saveBtn) saveBtn.disabled = false;
  }
}

/**
 * 为当前播放曲目读取并渲染纯歌词视图与最下方双行歌词条；缺失歌词时自动下载一次，失败则不再重试。
 */
async function loadLyricsForTrack(track) {
  state.rawLyricText = '';
  state.lyricOffsetSec = 0;
  state.lyricLines = [];
  state.activeLyricIdx = -1;
  state.lyricLoading = true;
  updateLyricSyncUI();
  renderBottomLyricBar(-1);
  const box = $('#stageLyrics');
  box.innerHTML = '<div class="lyric-empty">正在读取歌词…</div>';
  let raw = '';
  let autoFetched = false;
  let autoFetchFailed = false;
  const alreadyFailed = state.lyricFetchFailedKeys.has(track.key);
  try {
    if (track.kind === 'local') {
      raw = track.lyricText || '';
    } else if (track.lyricUrl) {
      let fetchUrl = track.lyricUrl;
      if ((track.kind === 'library' || track.kind === 'online') && !alreadyFailed) {
        fetchUrl += (fetchUrl.includes('?') ? '&' : '?') + 'auto_fetch=1';
      }
      if (!(track.kind === 'chart' && alreadyFailed)) {
        const resp = await fetch(fetchUrl, { cache: 'no-store' });
        if (resp.ok) {
          const data = await resp.json();
          raw = data.lyric || '';
          autoFetched = !!data.auto_fetched;
          autoFetchFailed = !!data.auto_fetch_failed;
        }
      }
    }
  } catch {
    raw = '';
    autoFetchFailed = true;
  }
  if (state.currentTrack?.key !== track.key) return;
  state.lyricLoading = false;
  state.rawLyricText = raw;
  state.lyricLines = parseLRC(raw);
  updateLyricSyncUI();
  if (!state.lyricLines.length) {
    if (autoFetchFailed || (!raw && track.kind !== 'local')) {
      state.lyricFetchFailedKeys.add(track.key);
    }
    box.innerHTML = '<div class="lyric-empty">暂无同步歌词（自动下载未匹配，已停止重复尝试；本地曲目可右键手动补词或导入 .lrc）</div>';
    renderBottomLyricBar(-1);
    return;
  }
  state.lyricFetchFailedKeys.delete(track.key);
  if (track.kind === 'library' && track.raw) {
    track.raw.has_lyric = true;
    $('#stageFetchLyricBtn').textContent = '重新匹配歌词';
  }
  if (autoFetched && track.kind === 'library') {
    showToast(`已自动下载并保存歌词：${track.title}`);
    if (state.view === 'library') refreshLibrary($('#searchInput').value);
    else if (state.view === 'playlist' && state.activePlaylistId) loadPlaylistTracks(state.activePlaylistId, $('#searchInput').value);
  }
  box.innerHTML = '';
  state.lyricLines.forEach((line, idx) => {
    const div = document.createElement('div');
    div.className = 'lrc-line';
    div.dataset.idx = String(idx);
    div.textContent = line.text;
    if (line.time !== null) {
      div.title = `点击跳至 ${fmtTime(line.time)}`;
      div.onclick = () => {
        if (Number.isFinite(audio.duration)) audio.currentTime = Math.max(0, line.time - (state.lyricOffsetSec || 0));
      };
    }
    box.appendChild(div);
  });
  syncActiveLyric(audio.currentTime || 0, true);
}

/**
 * 随音频播放进度与同步偏移高亮并平滑居中滚动当前歌词行，同时刷新最下方双行实时歌词条。
 */
function syncActiveLyric(currentSec, force = false) {
  if (!state.lyricLines.length || state.lyricLines[0].time === null) {
    if (force) renderBottomLyricBar(-1);
    return;
  }
  const effectiveSec = Math.max(0, currentSec + (state.lyricOffsetSec || 0));
  let idx = -1;
  for (let i = 0; i < state.lyricLines.length; i++) {
    if (state.lyricLines[i].time <= effectiveSec + 0.18) idx = i;
    else break;
  }
  if (!force && idx === state.activeLyricIdx) return;
  state.activeLyricIdx = idx;
  renderBottomLyricBar(idx);
  const box = $('#stageLyrics');
  box.querySelectorAll('.lrc-line.active').forEach((el) => el.classList.remove('active'));
  const target = box.querySelector(`.lrc-line[data-idx="${idx}"]`);
  if (target) {
    target.classList.add('active');
    if (!$('#lyricsStage').hidden) {
      const top = target.offsetTop - box.clientHeight / 2 + target.clientHeight / 2;
      box.scrollTo({ top: Math.max(0, top), behavior: force ? 'auto' : 'smooth' });
    }
  }
}

const mediaActionTimestamps = {};

/**
 * 判断物理多媒体键动作是否在极短时间内已被 MediaSession 或 keydown 处理，避免双重触发。
 */
function shouldSkipDuplicateMediaAction(action, windowMs = 300) {
  const now = performance.now();
  const prev = mediaActionTimestamps[action] || 0;
  if (now - prev < windowMs) return true;
  mediaActionTimestamps[action] = now;
  return false;
}

/**
 * 停止当前播放并归零进度条与歌词状态（供物理停止键与 MediaSession stop 使用）。
 */
function stopPlayback() {
  audio.pause();
  if (Number.isFinite(audio.duration) && audio.duration > 0) {
    audio.currentTime = 0;
  }
  $('#curTime').textContent = '0:00';
  $('#seekFill').style.width = '0%';
  $('#seekThumb').style.left = '0%';
  syncActiveLyric(0, true);
  syncMediaSessionPlaybackState('none');
  if (state.currentTrack) showToast(`已停止播放：${state.currentTrack.title}`);
}

/**
 * 同步浏览器 Media Session 的播放状态与进度条位置（供系统媒体浮层与物理媒体键识别状态）。
 */
function syncMediaSessionPlaybackState(forceState = null) {
  if (!('mediaSession' in navigator)) return;
  try {
    if (forceState) {
      navigator.mediaSession.playbackState = forceState;
    } else if (!state.currentTrack) {
      navigator.mediaSession.playbackState = 'none';
    } else {
      navigator.mediaSession.playbackState = audio.paused ? 'paused' : 'playing';
    }
  } catch {
    // 忽略部分浏览器不支持 playbackState
  }
  try {
    if (
      typeof navigator.mediaSession.setPositionState === 'function'
      && Number.isFinite(audio.duration)
      && audio.duration > 0
    ) {
      navigator.mediaSession.setPositionState({
        duration: audio.duration,
        playbackRate: audio.playbackRate || 1,
        position: Math.min(audio.duration, Math.max(0, audio.currentTime || 0)),
      });
    }
  } catch {
    // 忽略部分浏览器不支持 setPositionState
  }
}

/**
 * 同步浏览器 Media Session 元数据与系统物理媒体按键控制（播放/暂停/停止/上下首/快进退）。
 */
function updateMediaSession(track) {
  if (!('mediaSession' in navigator)) return;
  try {
    navigator.mediaSession.metadata = new MediaMetadata({
      title: track.title,
      artist: track.artist || '未知艺人',
      album: track.album || '声轨音乐',
    });
  } catch {
    // 忽略部分浏览器不支持 MediaMetadata
  }
  const bindAction = (action, handler) => {
    try {
      navigator.mediaSession.setActionHandler(action, handler);
    } catch {
      // 单个 action 不支持时不影响其余媒体键注册
    }
  };
  bindAction('play', () => {
    if (shouldSkipDuplicateMediaAction('playpause')) return;
    if (state.currentTrack) audio.play().catch(() => {});
    else if (state.queue.length) loadAndPlayTrack(state.queue[0]);
  });
  bindAction('pause', () => {
    if (shouldSkipDuplicateMediaAction('playpause')) return;
    audio.pause();
  });
  bindAction('stop', () => {
    if (shouldSkipDuplicateMediaAction('stop')) return;
    stopPlayback();
  });
  bindAction('previoustrack', () => {
    if (shouldSkipDuplicateMediaAction('prev')) return;
    stepTrack(-1);
  });
  bindAction('nexttrack', () => {
    if (shouldSkipDuplicateMediaAction('next')) return;
    stepTrack(1);
  });
  bindAction('seekbackward', (details) => {
    seekAudioBySeconds(-(details?.seekOffset || 20));
  });
  bindAction('seekforward', (details) => {
    seekAudioBySeconds(details?.seekOffset || 20);
  });
  bindAction('seekto', (details) => {
    if (Number.isFinite(details?.seekTime) && Number.isFinite(audio.duration) && audio.duration > 0) {
      audio.currentTime = Math.min(audio.duration, Math.max(0, details.seekTime));
      syncActiveLyric(audio.currentTime, true);
      syncMediaSessionPlaybackState();
    }
  });
  syncMediaSessionPlaybackState();
}

/**
 * 在当前主列表中高亮正在播放的曲目行。
 */
function highlightPlayingRow() {
  const key = state.currentTrack?.key || '';
  document.querySelectorAll('#trackList .track-row, #chartsGrid .chart-item').forEach((row) => {
    row.classList.toggle('playing', !!key && row.dataset.key === key);
  });
}

/* =========================================================================
 * 首页四大排行榜模块（酷我热歌/飙升 + 网易云热歌/飙升）
 * ========================================================================= */

/**
 * 加载后端缓存的四个排行榜列表并在首页渲染。
 */
async function loadCharts() {
  try {
    const data = await apiFetch('/charts');
    state.charts = data.charts || [];
    state.chartsUpdatedAt = data.updated_at || '';
    if (state.view === 'online' && !state.onlineSearchActive) {
      renderChartsGrid();
    }
  } catch (err) {
    showToast('读取排行榜失败：' + err.message);
  }
}

/**
 * 手动调用定时刷新接口立即更新四个排行榜缓存（失败自动沿用旧缓存）。
 */
async function refreshChartsManual() {
  const btn = $('#refreshChartsBtn');
  btn.disabled = true;
  btn.textContent = '刷新中…';
  try {
    const res = await apiFetch('/charts/refresh');
    state.charts = res.charts || [];
    state.chartsUpdatedAt = res.updated_at || '';
    renderChartsGrid();
    const okNum = (res.refreshed || []).length;
    const keptNum = (res.kept_previous || []).length;
    showToast(keptNum ? `榜单刷新：更新 ${okNum} 个，保留旧缓存 ${keptNum} 个` : `全部 ${okNum} 个排行榜已更新`);
  } catch (err) {
    showToast('刷新榜单失败：' + err.message);
  } finally {
    btn.disabled = false;
    btn.textContent = '刷新榜单';
  }
}

/**
 * 渲染首页四个排行榜卡片与 20 首试听/下载列表。
 */
function renderChartsGrid() {
  const grid = $('#chartsGrid');
  if (!grid) return;
  $('#chartsUpdatedAt').textContent = state.chartsUpdatedAt
    ? `缓存更新时间：${state.chartsUpdatedAt.replace('T', ' ').slice(0, 19)}`
    : '等待初始化缓存';
  grid.innerHTML = '';
  if (!state.charts.length) {
    grid.innerHTML = '<div style="padding:20px;color:var(--muted);font-size:13px">暂无榜单缓存，可点击上方“刷新榜单”。</div>';
    return;
  }
  state.charts.forEach((chart) => {
    const card = document.createElement('article');
    card.className = 'chart-card';
    const items = chart.items || [];
    const playableList = items.map((it) => toPlayableTrack('chart', { ...it, chart_id: chart.id, platform_label: chart.platform_label }));

    card.innerHTML = `
      <div class="chart-card-head">
        <div class="chart-card-title">
          <h2>${esc(chart.name)}</h2>
          <span class="tag">${esc(chart.platform_label || '')}</span>
          <span class="nav-badge">${items.length} 首</span>
        </div>
        <button type="button" class="mini-btn chart-play-all">播放本榜</button>
      </div>
      <ol class="chart-list"></ol>
    `;
    card.querySelector('.chart-play-all').onclick = () => {
      if (!playableList.length) return showToast('该榜单暂无曲目');
      playFromList(playableList, 0);
    };

    const ol = card.querySelector('.chart-list');
    ol.style.setProperty('--chart-rows', String(Math.max(1, Math.ceil(items.length / 2))));
    items.forEach((item, idx) => {
      const p = playableList[idx];
      const li = document.createElement('li');
      li.className = 'chart-item' + (state.currentTrack?.key === p.key ? ' playing' : '');
      li.dataset.key = p.key;
      li.title = '双击播放试听 · 右键下载或添加进收藏夹';
      const subParts = [item.singers || '未知艺人', item.duration || ''].filter(Boolean).join(' · ');
      li.innerHTML = `
        <span class="chart-rank ${item.rank <= 3 ? 'top' : ''}">${item.rank}</span>
        <div class="chart-song">
          <div class="chart-song-name" title="${esc(item.song_name)}">${esc(item.song_name)}</div>
          <div class="chart-song-sub" title="${esc(subParts)}">${esc(subParts)}</div>
        </div>
      `;
      li.ondblclick = () => playFromList(playableList, idx);
      li.oncontextmenu = (e) => openTrackContextMenu(e, {
        kind: 'chart',
        chartId: chart.id,
        itemId: item.item_id,
        songName: item.song_name,
        singers: item.singers || '未知艺人',
        playable: p,
        playableList,
        idx,
        rowEl: li,
      });
      ol.appendChild(li);
    });
    grid.appendChild(card);
  });
}

/**
 * 关闭自定义深色右键菜单并取消当前行高亮。
 */
function closeTrackContextMenu() {
  const menu = $('#trackContextMenu');
  if (menu) menu.hidden = true;
  if (state.ctxRowEl) {
    state.ctxRowEl.classList.remove('ctx-active');
    state.ctxRowEl = null;
  }
}

/**
 * 通用自定义深色右键菜单渲染器（支持主项、危险项、分隔线与自动防溢出二级子菜单）。
 */
function showCustomContextMenu(ev, { header = '', headerTitle = '', rowEl = null, items = [] }) {
  ev.preventDefault();
  ev.stopPropagation();
  closeTrackContextMenu();

  const menu = $('#trackContextMenu');
  if (!menu || !items.length) return;
  if (rowEl) {
    state.ctxRowEl = rowEl;
    rowEl.classList.add('ctx-active');
  }
  menu.innerHTML = '';

  if (header) {
    const hdr = document.createElement('div');
    hdr.className = 'ctx-header';
    hdr.textContent = header;
    hdr.title = headerTitle || header;
    menu.appendChild(hdr);
  }

  const submenus = [];
  const renderEntry = (entry, container) => {
    if (entry.sep) {
      const sep = document.createElement('div');
      sep.className = 'ctx-sep';
      container.appendChild(sep);
      return;
    }
    if (Array.isArray(entry.submenu) && entry.submenu.length) {
      const wrap = document.createElement('div');
      wrap.className = 'ctx-submenu-wrap';
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'ctx-item' + (entry.danger ? ' danger' : '');
      btn.innerHTML = `<span class="ctx-item-label">${esc(entry.label)}</span><span class="ctx-arrow">▸</span>`;
      btn.onclick = () => {
        if (entry.onClick) {
          closeTrackContextMenu();
          entry.onClick();
        }
      };
      wrap.appendChild(btn);

      const sub = document.createElement('div');
      sub.className = 'ctx-submenu';
      entry.submenu.forEach((subEntry) => renderEntry(subEntry, sub));
      wrap.appendChild(sub);
      container.appendChild(wrap);
      submenus.push(sub);
      return;
    }
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'ctx-item' + (entry.danger ? ' danger' : '');
    const badgeHtml = entry.badge !== undefined && entry.badge !== null
      ? `<span class="nav-badge">${esc(entry.badge)}</span>`
      : '';
    btn.innerHTML = `<span class="ctx-item-label">${esc(entry.label)}</span>${badgeHtml}`;
    btn.onclick = () => {
      closeTrackContextMenu();
      if (entry.onClick) entry.onClick();
    };
    container.appendChild(btn);
  };

  items.forEach((entry) => renderEntry(entry, menu));

  menu.hidden = false;
  const mw = menu.offsetWidth || 200;
  const mh = menu.offsetHeight || 160;
  const vw = window.innerWidth;
  const vh = window.innerHeight;
  const left = Math.max(8, Math.min(ev.clientX, vw - mw - 8));
  const top = Math.max(8, Math.min(ev.clientY, vh - mh - 8));
  menu.style.left = `${left}px`;
  menu.style.top = `${top}px`;
  submenus.forEach((sub) => {
    sub.classList.toggle('flip-left', left + mw + 220 > vw);
    sub.classList.toggle('flip-up', top + mh + 220 > vh);
  });
}

/**
 * 构造远端歌曲（排行榜 / 在线搜索）的“添加进收藏夹”二级子菜单项列表。
 */
function buildRemoteCollectSubmenu(target) {
  const sub = [
    {
      label: '★ 我的收藏',
      onClick: () => collectRemoteTrack(target, { playlistIds: [], favorite: true }),
    },
  ];
  if (state.playlists.length) {
    sub.push({ sep: true });
    state.playlists.forEach((pl) => {
      sub.push({
        label: `♪ ${pl.name}`,
        badge: pl.track_count || 0,
        onClick: () => collectRemoteTrack(target, { playlistIds: [pl.id], favorite: false }),
      });
    });
  }
  sub.push({ sep: true });
  sub.push({
    label: '＋ 选择多个 / 新建收藏夹…',
    onClick: () => openCollectRemoteDialog(target),
  });
  return sub;
}

/**
 * 构造本地曲库/歌单歌曲的“所属歌单”快速勾选二级子菜单项列表。
 */
function buildLocalPlaylistSubmenu(track) {
  const currentSet = new Set(track.playlist_ids || []);
  const sub = [];
  if (state.playlists.length) {
    state.playlists.forEach((pl) => {
      const checked = currentSet.has(pl.id);
      sub.push({
        label: `${checked ? '✓ ' : '　 '}${pl.name}`,
        badge: pl.track_count || 0,
        onClick: () => toggleLocalTrackPlaylistMembership(track, pl),
      });
    });
    sub.push({ sep: true });
  }
  sub.push({
    label: '＋ 多选管理 / 新建歌单…',
    onClick: () => openAddToPlaylistDialog(track),
  });
  return sub;
}

/**
 * 在右键子菜单中一键切换单首本地歌曲与某个歌单的指向关系（不复制不删除原文件）。
 */
async function toggleLocalTrackPlaylistMembership(track, playlist) {
  const next = new Set(track.playlist_ids || []);
  const adding = !next.has(playlist.id);
  if (adding) next.add(playlist.id);
  else next.delete(playlist.id);
  try {
    const res = await apiFetch(`/library/${track.id}/playlists`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ playlist_ids: Array.from(next) }),
    });
    track.playlist_ids = res.playlist_ids;
    track.playlists = res.playlists;
    showToast(adding ? `已将《${track.title}》加入歌单「${playlist.name}」` : `已将《${track.title}》移出歌单「${playlist.name}」`);
    await loadPlaylists();
    if (state.view === 'library') await refreshLibrary($('#searchInput').value);
    else if (state.view === 'playlist' && state.activePlaylistId) await loadPlaylistTracks(state.activePlaylistId, $('#searchInput').value);
  } catch (err) {
    showToast('更新歌单归属失败：' + err.message);
  }
}

/**
 * 触发单首 MP3 曲目的手动高品寻源与后台自动下载替换任务。
 */
async function triggerTrackQualityUpgrade(track) {
  try {
    const res = await apiFetch(`/library/${track.id}/upgrade-quality?force=true`, { method: 'POST' });
    showToast(res.message || `已加入后台高品查找队列：${track.title}`);
    if (res.upgrade_state === 'queued' || res.upgrade_state === 'running') {
      refreshDownloadQueues(true);
    }
  } catch (err) {
    showToast('触发高品升级失败：' + err.message);
  }
}

/**
 * 弹出覆盖全页面全部歌曲类型的自定义纯深色右键菜单。
 */
function openTrackContextMenu(ev, target) {
  const songLabel = `${target.songName || target.title || ''} - ${target.singers || target.artist || '未知艺人'}`;
  const header = target.songName || target.title || '歌曲操作';
  const items = [];

  // 1. 播放与入队动作
  if (target.onPlay) {
    items.push({ label: target.kind === 'chart' ? '▶ 播放试听' : '▶ 立即播放', onClick: target.onPlay });
  } else if (Array.isArray(target.playableList) && Number.isInteger(target.idx)) {
    items.push({
      label: target.kind === 'chart' ? '▶ 播放试听' : '▶ 立即播放',
      onClick: () => playFromList(target.playableList, target.idx),
    });
  }
  if (target.playable && !target.inQueue) {
    items.push({ label: '＋ 加入播放队列', onClick: () => appendToQueue(target.playable) });
  }

  // 2. 排行榜 / 在线曲目专属动作
  if (target.kind === 'chart' || target.kind === 'online') {
    if (items.length) items.push({ sep: true });
    items.push({
      label: '↓ 下载',
      onClick: () => {
        if (target.kind === 'chart') startChartDownload(target.chartId, target.itemId, songLabel);
        else startOnlineDownload(target.token, songLabel);
      },
    });
    items.push({
      label: '★ 添加进收藏夹',
      onClick: () => openCollectRemoteDialog(target),
      submenu: buildRemoteCollectSubmenu(target),
    });
  }

  // 3. 110 本地曲库 / 自定义歌单曲目专属动作
  if ((target.kind === 'library' || target.kind === 'playlist') && target.track) {
    const track = target.track;
    if (items.length) items.push({ sep: true });
    items.push({
      label: track.favorite ? '★ 取消收藏' : '☆ 收藏歌曲',
      onClick: () => toggleTrackFavorite(track),
    });
    items.push({
      label: '♪ 所属歌单',
      onClick: () => openAddToPlaylistDialog(track),
      submenu: buildLocalPlaylistSubmenu(track),
    });
    items.push({ label: '✎ 编辑歌曲信息', onClick: () => openTrackInfoDialog(track) });
    if (track.has_lyric) {
      items.push({ label: '词 编辑 / 查看歌词', onClick: () => openLyricEditor(track) });
      items.push({ label: '词 重新匹配歌词', onClick: () => fetchLyricForLocalTrack(track) });
    } else {
      items.push({ label: '词 在线补歌词', onClick: () => fetchLyricForLocalTrack(track) });
    }
    if (String(track.ext || '').toLowerCase() === 'mp3') {
      items.push({
        label: '⬆ 查找更高音质并自动替换',
        onClick: () => triggerTrackQualityUpgrade(track),
      });
    }
    items.push({
      label: '↑ 上传替换音频',
      onClick: () => triggerTrackAudioReplace(track),
    });
    if (track.audio_url) {
      items.push({
        label: '↓ 下载到本机',
        onClick: () => {
          const a = document.createElement('a');
          a.href = `${track.audio_url}?download=1`;
          a.download = '';
          document.body.appendChild(a);
          a.click();
          a.remove();
        },
      });
    }

    if (target.kind === 'playlist' && Number.isInteger(target.playlistIndex)) {
      if (target.playlistIndex > 0) {
        items.push({ label: '↑ 歌单中上移', onClick: () => movePlaylistTrack(target.playlistIndex, -1) });
      }
      if (target.playlistIndex < (target.playlistTotal || 0) - 1) {
        items.push({ label: '↓ 歌单中下移', onClick: () => movePlaylistTrack(target.playlistIndex, 1) });
      }
      items.push({ sep: true });
      items.push({
        label: '↩ 从当前歌单移出',
        danger: true,
        onClick: async () => {
          try {
            await apiFetch(`/playlists/${state.activePlaylistId}/tracks/${track.id}`, { method: 'DELETE' });
            showToast('已从歌单移除');
            await loadPlaylists();
            await loadPlaylistTracks(state.activePlaylistId, $('#searchInput').value);
          } catch (err) {
            showToast('移出失败：' + err.message);
          }
        },
      });
    } else if (!target.inQueue) {
      items.push({ sep: true });
      items.push({ label: '✕ 永久删除曲目', danger: true, onClick: () => deleteLocalTrack(track) });
    }
  }

  // 4. 本机临时播放曲目专属动作
  if (target.kind === 'local' && target.localItem) {
    const item = target.localItem;
    if (items.length) items.push({ sep: true });
    items.push({
      label: '↑ 上传并存至 110 曲库',
      onClick: async () => {
        const up = [item.rawFile];
        if (item.rawLrcFile) up.push(item.rawLrcFile);
        await uploadFilesToServer(up);
      },
    });
    if (!target.inQueue) {
      items.push({ sep: true });
      items.push({
        label: '✕ 从临时列表移除',
        danger: true,
        onClick: () => {
          URL.revokeObjectURL(item.audioUrl);
          state.localTracks = state.localTracks.filter((x) => x.key !== item.key);
          $('#localCountBadge').textContent = String(state.localTracks.length);
          renderCurrentViewList();
        },
      });
    }
  }

  // 5. 若是在播放队列中右键，末尾补充移出队列选项
  if (target.inQueue && target.onRemoveFromQueue) {
    items.push({ sep: true });
    items.push({ label: '✕ 从播放队列移除', danger: true, onClick: target.onRemoveFromQueue });
  }

  showCustomContextMenu(ev, { header, headerTitle: songLabel, rowEl: target.rowEl || null, items });
}

/**
 * 弹出左侧歌单导航项的自定义深色右键菜单（播放 / 编辑 / 删除）。
 */
function openPlaylistContextMenu(ev, pl, rowEl) {
  showCustomContextMenu(ev, {
    header: `歌单 · ${pl.name}`,
    rowEl,
    items: [
      {
        label: '▶ 播放此歌单',
        onClick: async () => {
          try {
            const data = await apiFetch(`/playlists/${pl.id}/tracks`);
            const list = (data.items || []).map((t) => toPlayableTrack('library', t));
            if (!list.length) return showToast('该歌单暂无曲目');
            playFromList(list, 0);
          } catch (err) {
            showToast('读取歌单失败：' + err.message);
          }
        },
      },
      { label: '✎ 编辑歌单名称/简介', onClick: () => openPlaylistDialog(pl) },
      { sep: true },
      {
        label: '✕ 删除歌单',
        danger: true,
        onClick: async () => {
          const ok = await confirmDialog('删除歌单', `确定删除歌单「${pl.name}」吗？\n不会删除 /mp3 目录下的歌曲原文件。`);
          if (!ok) return;
          try {
            await apiFetch(`/playlists/${pl.id}`, { method: 'DELETE' });
            showToast(`已删除歌单「${pl.name}」`);
            if (state.view === 'playlist' && state.activePlaylistId === pl.id) switchView('library');
            else await loadPlaylists();
          } catch (err) {
            showToast(err.message);
          }
        },
      },
    ],
  });
}

/**
 * 将统一播放队列对象转换为右键菜单上下文目标（供播放队列抽屉、底部播放栏与纯歌词页复用）。
 */
function buildContextTargetFromPlayable(track, extra = {}) {
  if (!track) return null;
  if (track.kind === 'chart') {
    return {
      kind: 'chart',
      chartId: track.chart_id,
      itemId: track.item_id,
      songName: track.title,
      singers: track.artist || '未知艺人',
      playable: track,
      ...extra,
    };
  }
  if (track.kind === 'online') {
    return {
      kind: 'online',
      token: track.token,
      songName: track.title,
      singers: track.artist || '未知艺人',
      playable: track,
      ...extra,
    };
  }
  if (track.kind === 'library') {
    const latest = state.libraryTracks.find((x) => x.id === track.id) || track.raw;
    return {
      kind: 'library',
      songName: latest?.title || track.title,
      singers: latest?.artist || track.artist || '未知艺人',
      track: latest,
      playable: track,
      ...extra,
    };
  }
  return {
    kind: 'local',
    songName: track.title,
    singers: track.artist || '本机文件',
    localItem: track.raw,
    playable: track,
    ...extra,
  };
}

/**
 * 同步更新左侧“下载管理”与底部“下载”角标数字（统一基于服务端全部下载队列）。
 */
function updateDownloadBadgeCount() {
  const total = state.downloadQueueItems.length;
  const active = state.downloadQueueItems.filter((it) => ['pending', 'searching', 'downloading'].includes(it.status)).length;
  state.activeUpgradeCount = active;
  $('#dlCount').textContent = String(active || total);
  const navBadge = $('#downloadNavBadge');
  if (navBadge) navBadge.textContent = String(total);
}

/**
 * 筛选当前下载管理视图应展示的队列任务列表。
 */
function getFilteredDownloadItems() {
  let items = state.downloadQueueItems || [];
  const f = state.downloadFilter || 'all';
  if (f === 'active') items = items.filter((it) => ['pending', 'searching', 'downloading'].includes(it.status));
  else if (f === 'done') items = items.filter((it) => it.status === 'done' || it.status === 'error');
  else if (f === 'manual') items = items.filter((it) => it.queue_type !== 'upgrade');
  else if (f === 'upgrade') items = items.filter((it) => it.queue_type === 'upgrade');
  if (state.view === 'downloads') {
    const q = ($('#searchInput')?.value || '').trim().toLowerCase();
    if (q) {
      items = items.filter((it) => `${it.title} ${it.artist} ${it.name} ${it.stage_text}`.toLowerCase().includes(q));
    }
  }
  return items;
}

/**
 * 删除单条下载队列任务（若进行中立即中止并清理临时文件，不删除已入库曲目）。
 */
async function deleteDownloadItem(item) {
  try {
    await apiFetch(`/downloads/${encodeURIComponent(item.id)}?queue_type=${encodeURIComponent(item.queue_type || '')}`, {
      method: 'DELETE',
    });
    state.downloadQueueItems = state.downloadQueueItems.filter((x) => !(x.id === item.id && x.queue_type === item.queue_type));
    updateDownloadBadgeCount();
    renderDownloadDrawer();
    if (state.view === 'downloads') renderDownloadsPage();
    showToast(`已从下载队列删除：${item.title || item.name}`);
  } catch (err) {
    showToast('删除队列任务失败：' + err.message);
  }
}

/**
 * 批量清理下载队列（scope=completed 清已完成/失败，scope=all 清空并中止全部队列）。
 */
async function clearDownloadQueue(scope = 'completed') {
  if (scope === 'all') {
    const ok = await confirmDialog('清空全部下载队列', '确定清空所有下载与高品升级队列吗？\n正在进行的任务会立即中止，已存入 /mp3 的正式曲库文件不受影响。');
    if (!ok) return;
  }
  try {
    const res = await apiFetch(`/downloads?scope=${encodeURIComponent(scope)}`, { method: 'DELETE' });
    showToast(res.deleted_total ? `已清理 ${res.deleted_total} 条下载队列记录` : '当前没有可清理的队列记录');
    await refreshDownloadQueues(false);
  } catch (err) {
    showToast('清理下载队列失败：' + err.message);
  }
}

/**
 * 渲染右侧快捷抽屉中的全部下载队列（每条支持直接删除）。
 */
function renderDownloadDrawer() {
  const ul = $('#dlList');
  if (!ul) return;
  const items = state.downloadQueueItems || [];
  ul.innerHTML = '';
  if (!items.length) {
    ul.innerHTML = '<li style="padding:20px;text-align:center;color:var(--muted-2);font-size:13px">暂无下载或升级任务</li>';
    return;
  }
  items.slice(0, 30).forEach((item) => {
    const li = document.createElement('li');
    li.className = 'drawer-item';
    const isActive = ['pending', 'searching', 'downloading'].includes(item.status);
    const pct = item.status === 'done'
      ? 100
      : (item.total ? Math.min(100, (item.downloaded / item.total) * 100) : (isActive ? 18 : 0));
    const leftText = item.downloaded
      ? `${fmtBytes(item.downloaded)}${item.total && item.total !== item.downloaded ? ' / ' + fmtBytes(item.total) : ''}`
      : item.queue_label;
    const rightHtml = item.status === 'done' && item.download_url
      ? `<a href="${esc(item.download_url)}" download>存到本机</a>`
      : esc(item.speed ? `${fmtBytes(item.speed)}/s` : item.queue_label);
    li.innerHTML = `
      <div class="drawer-row">
        <span class="drawer-name" title="${esc(item.title)}">${esc(item.title)}</span>
        <div style="display:flex;align-items:center;gap:6px;flex:none">
          <span class="drawer-sub">${esc(item.stage_text)}</span>
          <button type="button" class="mini-btn dl-del-btn" title="从队列删除">✕</button>
        </div>
      </div>
      <div class="dl-bar"><i style="width:${pct}%"></i></div>
      <div class="drawer-row"><span class="drawer-sub">${esc(leftText)}</span><span class="drawer-sub">${rightHtml}</span></div>
    `;
    li.querySelector('.dl-del-btn').onclick = (e) => {
      e.stopPropagation();
      deleteDownloadItem(item);
    };
    li.oncontextmenu = (e) => openDownloadItemContextMenu(e, item, li);
    ul.appendChild(li);
  });
}

/**
 * 渲染主工作区“下载管理”页面的完整队列列表与操作按钮。
 */
function renderDownloadsPage() {
  const ul = $('#dlManageList');
  const empty = $('#emptyState');
  if (!ul) return;
  const all = state.downloadQueueItems || [];
  const filtered = getFilteredDownloadItems();
  const activeCount = all.filter((it) => ['pending', 'searching', 'downloading'].includes(it.status)).length;
  $('#downloadsStatus').textContent = `共 ${all.length} 条任务 · 进行中 ${activeCount} 条 · 删除仅移出队列，不影响 /mp3 已入库音乐`;

  ul.innerHTML = '';
  empty.hidden = filtered.length > 0;
  if (!filtered.length) {
    $('#emptyTitle').textContent = all.length ? '当前筛选条件下没有下载任务' : '下载队列为空';
    $('#emptySub').textContent = '在首页榜单/在线搜索右键下载或添加收藏夹，或播放 MP3 触发后台自动高品升级后，所有队列都会统一汇总在这里供查看与删除。';
    return;
  }

  filtered.forEach((item, idx) => {
    const li = document.createElement('li');
    const dlKey = `dl:${item.queue_type}:${item.id}`;
    li.className = 'dl-manage-row' + (state.selectedKey === dlKey ? ' selected' : '');
    li.dataset.key = dlKey;
    const isActive = ['pending', 'searching', 'downloading'].includes(item.status);
    const pct = item.status === 'done'
      ? 100
      : (item.total ? Math.min(100, (item.downloaded / item.total) * 100) : (isActive ? 18 : 0));
    const qTagClass = item.queue_type === 'upgrade' ? 'tag lossless' : 'tag cn';
    const extTag = item.ext ? `<span class="tag">${esc(item.ext.toUpperCase())}</span>` : '';
    const subParts = [item.artist || '', item.updated_at || item.created_at || ''].filter(Boolean).join(' · ');
    const progText = item.downloaded
      ? `${fmtBytes(item.downloaded)}${item.total && item.total !== item.downloaded ? ' / ' + fmtBytes(item.total) : ''}${item.speed ? ' · ' + fmtBytes(item.speed) + '/s' : ''}`
      : (isActive ? '处理中…' : '—');
    const stateCls = item.status === 'done' ? ' done' : (item.status === 'error' ? ' error' : '');

    li.innerHTML = `
      <span class="track-idx">${idx + 1}</span>
      <div class="dl-manage-main">
        <div class="dl-manage-title">
          <span class="name-text" title="${esc(item.title)}">${esc(item.title)}</span>
          <span class="${qTagClass}">${esc(item.queue_label)}</span>
          ${extTag}
        </div>
        <div class="dl-manage-sub" title="${esc(subParts)}">${esc(subParts || item.name)}</div>
      </div>
      <div class="dl-manage-prog">
        <div class="dl-bar"><i style="width:${pct}%"></i></div>
        <div class="dl-manage-sub">${esc(progText)}</div>
      </div>
      <div class="dl-manage-state${stateCls}" title="${esc(item.stage_text)}">${esc(item.stage_text)}</div>
      <div class="dl-manage-actions">
        ${item.status === 'done' && item.download_url ? `<a class="act-btn" href="${esc(item.download_url)}" download>存到本机</a>` : ''}
        <button type="button" class="act-btn danger dl-row-del">${isActive ? '取消并删除' : '删除'}</button>
      </div>
    `;
    li.onclick = () => selectListRow(dlKey, li);
    li.querySelector('.dl-row-del').onclick = (e) => { e.stopPropagation(); deleteDownloadItem(item); };
    li.oncontextmenu = (e) => { selectListRow(dlKey, li); openDownloadItemContextMenu(e, item, li); };
    ul.appendChild(li);
  });
}

/**
 * 弹出下载队列条目的右键菜单（存到本机 / 删除队列任务）。
 */
function openDownloadItemContextMenu(ev, item, rowEl) {
  const isActive = ['pending', 'searching', 'downloading'].includes(item.status);
  const menuItems = [];
  if (item.status === 'done' && item.download_url) {
    menuItems.push({
      label: '↓ 保存音频到本机',
      onClick: () => {
        const a = document.createElement('a');
        a.href = item.download_url;
        a.download = '';
        document.body.appendChild(a);
        a.click();
        a.remove();
      },
    });
    menuItems.push({ sep: true });
  }
  menuItems.push({
    label: isActive ? '✕ 取消下载并从队列删除' : '✕ 从下载队列删除',
    danger: true,
    onClick: () => deleteDownloadItem(item),
  });
  showCustomContextMenu(ev, { header: item.title || item.name, rowEl, items: menuItems });
}

/**
 * 统一拉取服务端全部下载队列（手动/榜单下载 + MySQL 持久 MP3 高品升级队列），自动刷新页面与抽屉并在升级完成时提示。
 */
async function refreshDownloadQueues(isActiveTrigger = false) {
  clearTimeout(state.upgradePollTimer);
  state.upgradePollTimer = null;
  try {
    const data = await apiFetch('/downloads?limit=150');
    const items = data.items || [];
    state.downloadQueueItems = items;
    state.upgradeJobs = items.filter((it) => it.queue_type === 'upgrade');
    updateDownloadBadgeCount();
    renderDownloadDrawer();
    if (state.view === 'downloads') renderDownloadsPage();

    // 检测新完成的 MP3 自动高品升级任务，弹出提示并同步刷新列表与播放标签
    const newlyUpgraded = [];
    for (const item of state.upgradeJobs) {
      if (item.status === 'done' && item.upgraded) {
        if (!state.seenUpgradedJobs.has(item.id)) {
          state.seenUpgradedJobs.add(item.id);
          if (isActiveTrigger) newlyUpgraded.push(item);
        }
      }
    }
    if (newlyUpgraded.length) {
      const latest = newlyUpgraded[0];
      const extUpper = String(latest.ext || 'FLAC').toUpperCase();
      showToast(`已自动升级为 ${extUpper} 并删除旧 MP3：${latest.title}`);
      newlyUpgraded.forEach((job) => {
        const tid = job.track_id;
        const newExt = String(job.ext || 'flac').toLowerCase();
        const isLossless = ['flac', 'wav', 'alac', 'ape'].includes(newExt);
        state.queue.forEach((qTrack) => {
          if (qTrack.kind === 'library' && qTrack.id === tid) {
            qTrack.ext = newExt;
            qTrack.lossless = isLossless;
            if (qTrack.raw) {
              qTrack.raw.ext = newExt;
              qTrack.raw.lossless = isLossless;
              qTrack.raw.file = job.name || qTrack.raw.file;
            }
          }
        });
        if (state.currentTrack?.kind === 'library' && state.currentTrack.id === tid) {
          state.currentTrack.ext = newExt;
          state.currentTrack.lossless = isLossless;
          const badges = [];
          if (state.currentTrack.album) badges.push(`<span class="tag">${esc(state.currentTrack.album)}</span>`);
          badges.push(`<span class="tag ${isLossless ? 'lossless' : ''}">${esc(newExt.toUpperCase())}</span>`);
          if (state.currentTrack.source) badges.push(`<span class="tag">${esc(state.currentTrack.source)}</span>`);
          $('#stageMeta').innerHTML = badges.join('');
        }
      });
      await refreshLibrary(state.view === 'library' ? $('#searchInput').value : '');
      if (state.view === 'playlist' && state.activePlaylistId) {
        await loadPlaylistTracks(state.activePlaylistId, $('#searchInput').value);
      }
    }

    const activeCount = Number(data.active_count || 0);
    if (activeCount > 0 || state.view === 'downloads' || !$('#dlDrawer').hidden) {
      state.upgradePollTimer = setTimeout(() => refreshDownloadQueues(true), activeCount > 0 ? 1800 : 5000);
    }
  } catch {
    // 忽略偶发网络波动
  }
}

/**
 * 添加进收藏夹：默认按最高音质下载并建立收藏/歌单关联；若磁盘曲库已存在，则零下载直接更新数据库指向关系。
 */
async function collectRemoteTrack(target, { playlistIds = [], favorite = false } = {}) {
  const songLabel = `${target.songName} - ${target.singers}`;
  try {
    const endpoint = target.kind === 'chart' ? '/charts/download' : '/downloads';
    const payload = target.kind === 'chart'
      ? { chart_id: target.chartId, item_id: target.itemId, playlist_ids: playlistIds, favorite, skip_if_exists: true }
      : { token: target.token, playlist_ids: playlistIds, favorite, skip_if_exists: true };
    const res = await apiFetch(endpoint, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    if (res.already_exists || !res.download_id) {
      showToast(`曲库已存在，已更新收藏夹指向关系（未重复下载）：${target.songName}`);
      await Promise.all([
        refreshLibrary(state.view === 'library' ? $('#searchInput').value : ''),
        loadPlaylists(),
      ]);
      if (state.view === 'playlist' && state.activePlaylistId) {
        await loadPlaylistTracks(state.activePlaylistId, $('#searchInput').value);
      }
      return;
    }
    watchDownloadTask(res.download_id, songLabel, { collectAction: true });
  } catch (err) {
    showToast('添加进收藏夹失败：' + err.message);
  }
}

/**
 * 提交排行榜歌曲下载：不弹出品质提示，后台默认最高音质自动顺序降级存至 110 /mp3。
 */
async function startChartDownload(chartId, itemId, songLabel) {
  try {
    const res = await apiFetch('/charts/download', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ chart_id: chartId, item_id: itemId }),
    });
    watchDownloadTask(res.download_id, songLabel);
  } catch (err) {
    showToast('启动下载失败：' + err.message);
  }
}

/* =========================================================================
 * 50 个免登录音乐源选择器与在线流式搜歌（歌名 / 按歌词反查）
 * ========================================================================= */

/**
 * 拉取 50 个免登录音乐源分组并恢复上次本地勾选偏好。
 */
async function loadSourcesMeta() {
  try {
    const data = await apiFetch('/sources');
    state.sourcesMeta = data;
    if ($('#totalSourceCount')) $('#totalSourceCount').textContent = String(data.sources.length);
    const saved = JSON.parse(localStorage.getItem('music_selected_sources') || 'null');
    const validIds = new Set(data.sources.map((s) => s.id));
    if (Array.isArray(saved) && saved.some((id) => validIds.has(id))) {
      state.selectedSources = saved.filter((id) => validIds.has(id)).slice(0, data.max_per_search);
    } else {
      state.selectedSources = (data.default_sources || []).slice(0, data.max_per_search);
    }
    renderQuickSources();
  } catch (err) {
    showToast('读取音乐源失败：' + err.message);
  }
}

/**
 * 渲染在线搜索工具条中的快捷音源开关芯片与已选计数。
 */
function renderQuickSources() {
  $('#selectedSourceCount').textContent = String(state.selectedSources.length);
  localStorage.setItem('music_selected_sources', JSON.stringify(state.selectedSources));
  const wrap = $('#quickSources');
  wrap.innerHTML = '';
  const map = new Map(state.sourcesMeta.sources.map((s) => [s.id, s]));
  // 展示已勾选的前 6 个或默认 4 主力源方便一键切换
  const showIds = [...new Set([...state.selectedSources, ...(state.sourcesMeta.default_sources || [])])].slice(0, 6);
  showIds.forEach((sid) => {
    const src = map.get(sid);
    if (!src) return;
    const on = state.selectedSources.includes(sid);
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'chip' + (on ? ' on' : '');
    btn.innerHTML = `<span class="dot"></span>${esc(src.short)}`;
    btn.title = `${src.label}（${src.region === 'cn' ? '国内直连' : '海外代理'}）`;
    btn.onclick = () => toggleSourceId(sid);
    wrap.appendChild(btn);
  });
}

/**
 * 切换单个音源勾选状态，至少保留 1 个源且不超过上限。
 */
function toggleSourceId(sid) {
  const idx = state.selectedSources.indexOf(sid);
  if (idx >= 0) {
    if (state.selectedSources.length <= 1) {
      showToast('至少保留 1 个音乐源');
      return false;
    }
    state.selectedSources.splice(idx, 1);
  } else {
    const limit = state.sourcesMeta.max_per_search || 10;
    if (state.selectedSources.length >= limit) {
      showToast(`单次搜索最多同时勾选 ${limit} 个音乐源`);
      return false;
    }
    state.selectedSources.push(sid);
  }
  renderQuickSources();
  return true;
}

/**
 * 打开并渲染 50 源自定义深色分组选择弹窗。
 */
function openSourceDialog() {
  const dlg = $('#sourceDialog');
  $('#sourceFilterInput').value = '';
  renderSourceDialogGroups('');
  dlg.showModal();
}

/**
 * 按筛选关键字重绘弹窗中的分组音乐源芯片。
 */
function renderSourceDialogGroups(filterText) {
  const body = $('#sourceGroupsBody');
  const q = (filterText || '').trim().toLowerCase();
  const limit = state.sourcesMeta.max_per_search || 10;
  $('#dialogSourceCounter').textContent = `已选 ${state.selectedSources.length} / ${limit}`;
  body.innerHTML = '';

  for (const grp of state.sourcesMeta.groups) {
    const items = state.sourcesMeta.sources.filter((s) => {
      if (s.group !== grp.id) return false;
      if (!q) return true;
      return s.label.toLowerCase().includes(q) || s.short.toLowerCase().includes(q) || s.id.toLowerCase().includes(q);
    });
    if (!items.length) continue;
    const sec = document.createElement('div');
    sec.className = 'src-group';
    sec.innerHTML = `<div class="src-group-head"><span>${esc(grp.label)}（${items.length}）</span></div><div class="src-grid"></div>`;
    const grid = sec.querySelector('.src-grid');
    items.forEach((src) => {
      const chip = document.createElement('button');
      chip.type = 'button';
      chip.className = 'src-chip' + (state.selectedSources.includes(src.id) ? ' selected' : '');
      chip.innerHTML = `<span>${esc(src.label)}</span><span class="tag ${src.region}">${src.region === 'cn' ? '直连' : '代理'}</span>`;
      chip.onclick = () => {
        if (toggleSourceId(src.id)) {
          chip.classList.toggle('selected', state.selectedSources.includes(src.id));
          $('#dialogSourceCounter').textContent = `已选 ${state.selectedSources.length} / ${limit}`;
        }
      };
      grid.appendChild(chip);
    });
    body.appendChild(sec);
  }
}

/**
 * 执行在线多源 SSE 流式搜歌，支持“搜歌名”与“按歌词找歌”两种模式。
 */
function runOnlineSearch(overrideKeyword = null, overrideMode = null) {
  const keyword = (overrideKeyword ?? $('#searchInput').value).trim();
  if (!keyword) {
    showToast('请输入歌名、歌手或歌词片段');
    return;
  }
  const mode = overrideMode || state.searchMode;
  if (state.searchES) {
    state.searchES.close();
    state.searchES = null;
  }

  state.onlineTracks = [];
  if (mode === 'song' && overrideKeyword === null) {
    state.lyricCandidates = [];
    renderLyricCandidates();
  }
  renderCurrentViewList();
  $('#onlineStatus').innerHTML = `<span class="spinner"></span>${mode === 'lyric' ? '正在按歌词反查并多源搜歌…' : '多源流式搜索中…'}`;
  $('#searchSubmitBtn').disabled = true;

  const url = `${API}/search?q=${encodeURIComponent(keyword)}&sources=${encodeURIComponent(state.selectedSources.join(','))}&mode=${encodeURIComponent(mode)}`;
  const es = new EventSource(url);
  state.searchES = es;
  let finished = false;

  es.addEventListener('lyric_candidates', (ev) => {
    const data = JSON.parse(ev.data);
    state.lyricCandidates = data.candidates || [];
    renderLyricCandidates();
    if (state.lyricCandidates.length) {
      $('#onlineStatus').innerHTML = `<span class="spinner"></span>已匹配到 ${state.lyricCandidates.length} 首候选歌，正在自动拉取音源…`;
    } else {
      $('#onlineStatus').innerHTML = '<span class="spinner"></span>歌词库未直接匹配，已回退直接多源搜歌…';
    }
  });

  es.addEventListener('result', (ev) => {
    const track = JSON.parse(ev.data);
    state.onlineTracks.push(track);
    if (state.view === 'online') renderCurrentViewList();
    $('#onlineStatus').innerHTML = `<span class="spinner"></span>已实时解析 ${state.onlineTracks.length} 首…`;
  });

  es.addEventListener('done', () => {
    finished = true;
    es.close();
    state.searchES = null;
    $('#searchSubmitBtn').disabled = false;
    $('#onlineStatus').textContent = state.onlineTracks.length ? `共找到 ${state.onlineTracks.length} 首可播纯音频` : '未找到可用音频，可换词或启用更多音乐源';
    if (state.view === 'online') renderCurrentViewList();
  });

  es.onerror = () => {
    if (finished) return;
    es.close();
    state.searchES = null;
    $('#searchSubmitBtn').disabled = false;
    $('#onlineStatus').textContent = state.onlineTracks.length ? `已返回 ${state.onlineTracks.length} 首` : '搜索连接中断，请重试';
  };
}

/**
 * 渲染在线“按歌词找歌”反查出来的候选歌曲卡片，点击可立即全网搜该歌。
 */
function renderLyricCandidates() {
  const bar = $('#lyricCandidatesBar');
  const list = $('#lyricCandidatesList');
  if (state.view !== 'online' || !state.onlineSearchActive || !state.lyricCandidates.length) {
    bar.hidden = true;
    list.innerHTML = '';
    return;
  }
  bar.hidden = false;
  list.innerHTML = '';
  state.lyricCandidates.forEach((cand, idx) => {
    const card = document.createElement('button');
    card.type = 'button';
    card.className = 'cand-card' + (idx === 0 ? ' active' : '');
    card.innerHTML = `
      <div class="cand-name">${esc(cand.song_name)}</div>
      <div class="cand-sub">${esc(cand.singers)} · ${esc(cand.provider_label || '')}</div>
      ${cand.matched_lyric ? `<div class="cand-lrc">“${esc(cand.matched_lyric)}”</div>` : ''}
    `;
    card.onclick = () => {
      list.querySelectorAll('.cand-card').forEach((c) => c.classList.remove('active'));
      card.classList.add('active');
      state.onlineSearchActive = true;
      const query = `${cand.song_name} ${(cand.singers || '').split(',')[0]}`.trim();
      runOnlineSearch(query, 'song');
    };
    list.appendChild(card);
  });
}

/* =========================================================================
 * 在线下载到 110 /mp3（默认最高音质自动顺序降级，含 SSE 进度与自动同存 .lrc）
 * ========================================================================= */

/**
 * 订阅后台下载任务 SSE 进度并同步刷新统一“下载管理”与右侧抽屉。
 */
function watchDownloadTask(downloadId, songLabel, options = {}) {
  state.dlCount += 1;
  showToast(options.collectAction ? `正在下载并加入收藏夹：${songLabel}` : `开始按最高音质下载至 110：${songLabel}`);
  refreshDownloadQueues(true);

  const es = new EventSource(`${API}/downloads/${downloadId}/progress`);
  es.addEventListener('progress', (ev) => {
    const d = JSON.parse(ev.data);
    if (d.status === 'error') {
      es.close();
      showToast('下载失败：' + (d.message || '未知错误'));
      refreshDownloadQueues(true);
      return;
    }
    if (d.status === 'done') {
      es.close();
      if (d.duplicate) {
        showToast(options.collectAction ? `曲库已存在，已更新收藏夹指向关系：${d.name || songLabel}` : `曲库已存在唯一文件：${d.name || songLabel}`);
      } else {
        showToast(options.collectAction ? `已下载并添加至收藏夹：${d.name || songLabel}` : `已保存至 110 曲库：${d.name || songLabel}`);
      }
      refreshDownloadQueues(true);
      refreshLibrary(state.view === 'library' ? $('#searchInput').value : '');
      loadPlaylists();
    }
  });
  es.onerror = () => {
    es.close();
    refreshDownloadQueues(false);
  };
}

/**
 * 启动在线歌曲后台分块下载至 110 /mp3 并订阅实时进度。
 */
async function startOnlineDownload(token, songLabel, playlistId = null) {
  try {
    const res = await apiFetch('/downloads', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ token, playlist_id: playlistId }),
    });
    watchDownloadTask(res.download_id, songLabel);
  } catch (err) {
    showToast('启动下载失败：' + err.message);
  }
}

/* =========================================================================
 * 110 本地曲库：扫描、三层模糊搜歌名/歌词、上传音频与 .lrc、补歌词、删除
 * ========================================================================= */

/**
 * 加载或按关键词模糊搜索 110 本地曲库（支持仅看收藏筛选）。
 */
async function refreshLibrary(query = '') {
  try {
    const q = (query || '').trim();
    const params = new URLSearchParams();
    if (q) params.set('q', q);
    if (state.libraryFavOnly) params.set('favorite', '1');
    const qs = params.toString();
    const data = await apiFetch(qs ? `/library?${qs}` : '/library');
    state.libraryTracks = data.items || [];
    if (!state.libraryFavOnly && !q) {
      $('#libraryCountBadge').textContent = String(data.total || 0);
    }
    if (state.view === 'library') {
      const favTip = state.libraryFavOnly ? '（仅看收藏）' : '';
      $('#libraryStatus').textContent = q
        ? `模糊匹配到 ${state.libraryTracks.length} 首（共 ${data.total} 首）${favTip}· 点击命中歌词可直跳该句试听`
        : `共 ${data.total} 首歌曲${favTip} · 数据库记录元数据与多歌单归属，/mp3 目录仅存歌曲与歌词`;
      renderCurrentViewList();
    }
  } catch (err) {
    showToast('读取 110 曲库失败：' + err.message);
  }
}

/**
 * 触发后端扫描 /resources/mp3 目录并同步新放入或删除的文件。
 */
async function scanLibrary() {
  const btn = $('#scanLibraryBtn');
  btn.disabled = true;
  try {
    const res = await apiFetch('/library/scan', { method: 'POST' });
    showToast(`扫描完成：共 ${res.total} 首（新增 ${res.added}，更新 ${res.updated}，清理 ${res.removed}）`);
    await refreshLibrary($('#searchInput').value);
    await loadPlaylists();
  } catch (err) {
    showToast('扫描失败：' + err.message);
  } finally {
    btn.disabled = false;
  }
}

/**
 * 批量上传本地音频与 .lrc 文件至 110 /mp3（保持原始文件名，平铺写入）。
 */
async function uploadFilesToServer(fileList, playlistId = null) {
  const files = Array.from(fileList || []).filter((f) => {
    const ext = (f.name.split('.').pop() || '').toLowerCase();
    return ext === 'lrc' || AUDIO_EXTS.has(ext);
  });
  if (!files.length) {
    showToast('未检测到支持的音频或 .lrc 歌词文件');
    return;
  }
  const fd = new FormData();
  files.forEach((f) => fd.append('files', f, f.name));
  if (playlistId) fd.append('playlist_id', String(playlistId));
  showToast(`正在上传 ${files.length} 个文件至 110 /mp3…`);
  try {
    const res = await apiFetch('/library/upload', { method: 'POST', body: fd });
    const skipTip = res.skipped?.length ? `，跳过 ${res.skipped.length} 个` : '';
    showToast(`上传成功：音频 ${res.uploaded_audio} 首，歌词 ${res.uploaded_lyrics} 份${skipTip}`);
    await refreshLibrary(state.view === 'library' ? $('#searchInput').value : '');
    await loadPlaylists();
    if (state.view === 'playlist' && state.activePlaylistId) {
      await loadPlaylistTracks(state.activePlaylistId, $('#searchInput').value);
    }
  } catch (err) {
    showToast('上传失败：' + err.message);
  }
}

/**
 * 触发单首本地曲目的“上传替换音频”文件选择框（保持曲目 ID、歌单与收藏不变）。
 */
function triggerTrackAudioReplace(track) {
  if (!track || !track.id) return;
  const input = $('#replaceTrackAudioInput');
  if (!input) return;
  state.replacingTrack = track;
  input.value = '';
  input.click();
}

/**
 * 上传本机单个高音质音频原地替换指定本地曲目，并在替换后刷新列表、队列与正在播放音源。
 */
async function replaceTrackAudioOnServer(track, file) {
  if (!track || !track.id || !file) return;
  const ext = (file.name.split('.').pop() || '').toLowerCase();
  if (VIDEO_EXTS.has(ext)) {
    showToast('禁止上传视频或 MV 文件');
    return;
  }
  if (!AUDIO_EXTS.has(ext)) {
    showToast('请选择支持的纯音频文件（如 FLAC / WAV / MP3 / M4A 等）');
    return;
  }
  const fd = new FormData();
  fd.append('file', file, file.name);
  showToast(`正在上传替换《${track.title}》的音频…`);
  try {
    const res = await apiFetch(`/library/${track.id}/replace`, { method: 'POST', body: fd });
    const updated = res.track;
    const oldExt = String(res.old_ext || track.ext || '').toUpperCase() || '音频';
    const newExt = String(res.new_ext || updated?.ext || ext).toUpperCase();
    const bitrateTip = updated?.bitrate_kbps ? `（${updated.bitrate_kbps} kbps）` : '';
    showToast(`已替换《${updated?.title || track.title}》：${oldExt} → ${newExt}${bitrateTip}`);

    if (updated) {
      const freshAudioUrl = `${updated.audio_url}?v=${Date.now()}`;
      state.queue.forEach((qTrack) => {
        if (qTrack.kind === 'library' && qTrack.id === updated.id) {
          qTrack.title = updated.title;
          qTrack.artist = updated.artist || '未知艺人';
          qTrack.album = updated.album || '';
          qTrack.source = updated.source || 'upload';
          qTrack.ext = updated.ext || '';
          qTrack.lossless = !!updated.lossless;
          qTrack.audioUrl = freshAudioUrl;
          qTrack.raw = updated;
        }
      });

      if (state.currentTrack?.kind === 'library' && state.currentTrack.id === updated.id) {
        const curTime = Number.isFinite(audio.currentTime) ? audio.currentTime : 0;
        const wasPlaying = !audio.paused && !audio.ended;
        state.currentTrack.title = updated.title;
        state.currentTrack.artist = updated.artist || '未知艺人';
        state.currentTrack.album = updated.album || '';
        state.currentTrack.source = updated.source || 'upload';
        state.currentTrack.ext = updated.ext || '';
        state.currentTrack.lossless = !!updated.lossless;
        state.currentTrack.audioUrl = freshAudioUrl;
        state.currentTrack.raw = updated;

        const badges = [];
        if (state.currentTrack.album) badges.push(`<span class="tag">${esc(state.currentTrack.album)}</span>`);
        if (state.currentTrack.ext) {
          badges.push(`<span class="tag ${state.currentTrack.lossless ? 'lossless' : ''}">${esc(state.currentTrack.ext.toUpperCase())}</span>`);
        }
        if (state.currentTrack.source) badges.push(`<span class="tag">${esc(state.currentTrack.source)}</span>`);
        $('#stageMeta').innerHTML = badges.join('');

        state.pendingSeekSec = curTime > 0 ? curTime : null;
        audio.src = freshAudioUrl;
        audio.load();
        if (wasPlaying) {
          audio.play().catch(() => {});
        }
        loadLyricsForTrack(state.currentTrack);
      }
      renderQueueDrawer();
    }

    await refreshLibrary(state.view === 'library' ? $('#searchInput').value : '');
    await loadPlaylists();
    if (state.view === 'playlist' && state.activePlaylistId) {
      await loadPlaylistTracks(state.activePlaylistId, $('#searchInput').value);
    }
  } catch (err) {
    showToast('替换音频失败：' + err.message);
  }
}

/**
 * 一键按音频精确时长免登录在线匹配或重抓本地曲目的 .lrc 歌词并更新模糊索引。
 */
async function fetchLyricForLocalTrack(track) {
  const providerLabels = { qq: 'QQ音乐', kugou: '酷狗音乐', netease: '网易云', lrclib: 'LRCLIB' };
  showToast(`正在按时长精准匹配《${track.title}》歌词…`);
  try {
    const res = await apiFetch(`/library/${track.id}/fetch-lyric`, { method: 'POST' });
    const label = providerLabels[res.provider] || res.provider || '在线歌词库';
    showToast(`已匹配并保存歌词（来源：${label}）`);
    await refreshLibrary(state.view === 'library' ? $('#searchInput').value : '');
    if (state.activePlaylistId && state.view === 'playlist') await loadPlaylistTracks(state.activePlaylistId);
    if (state.currentTrack?.key === `library:${track.id}`) {
      if (state.currentTrack.raw) state.currentTrack.raw.has_lyric = true;
      await loadLyricsForTrack(state.currentTrack);
    }
  } catch (err) {
    showToast('匹配歌词失败：' + err.message);
  }
}

/**
 * 打开自定义深色歌词编辑/导入弹窗。
 */
async function openLyricEditor(track) {
  state.editingLyricTrack = track;
  $('#lyricEditorTitle').textContent = `歌词管理 · ${track.title}`;
  $('#lyricTextarea').value = '正在读取…';
  $('#lyricEditorDialog').showModal();
  try {
    const res = await apiFetch(`/library/${track.id}/lyric`);
    $('#lyricTextarea').value = res.lyric || '';
  } catch {
    $('#lyricTextarea').value = '';
  }
}

/**
 * 单击选中当前主列表或下载队列中的一行，供 Delete 快捷键等操作定位目标。
 */
function selectListRow(key, rowEl = null) {
  state.selectedKey = key;
  document.querySelectorAll('#trackList .track-row.selected, #dlManageList .dl-manage-row.selected').forEach((el) => {
    el.classList.remove('selected');
  });
  if (rowEl) rowEl.classList.add('selected');
}

/**
 * 按步长增减音量（上下方向键），并同步更新音量条与提示文案。
 */
function adjustVolumeByStep(delta) {
  const base = state.muted ? 0 : (Number.isFinite(state.volume) ? state.volume : 0.8);
  const next = Math.round(Math.min(1, Math.max(0, base + delta)) * 100) / 100;
  setVolume(next);
  const pct = Math.round(next * 100);
  showToast(pct === 0 ? '音量：0%（静音）' : `音量：${pct}%`);
}

/**
 * 将当前音频播放进度快进或快退指定秒数（默认左右方向键 ±20 秒）。
 */
function seekAudioBySeconds(deltaSec) {
  if (!state.currentTrack || !Number.isFinite(audio.duration) || audio.duration <= 0) {
    return;
  }
  const next = Math.min(audio.duration, Math.max(0, (audio.currentTime || 0) + deltaSec));
  audio.currentTime = next;
  const pct = Math.min(100, (next / audio.duration) * 100);
  $('#curTime').textContent = fmtTime(next);
  $('#seekFill').style.width = `${pct}%`;
  $('#seekThumb').style.left = `${pct}%`;
  syncActiveLyric(next, true);
  showToast(`${deltaSec >= 0 ? '快进' : '快退'} ${Math.abs(deltaSec)} 秒（${fmtTime(next)}）`);
}

/**
 * 响应 Delete 快捷键删除当前视图中选中的曲目或下载队列任务（均经确认弹窗并支持回车确认）。
 */
async function triggerDeleteForSelected() {
  if (state.view === 'library') {
    const list = state.libraryTracks || [];
    let idx = list.findIndex((t) => `library:${t.id}` === state.selectedKey);
    if (idx < 0 && state.currentTrack?.kind === 'library') {
      idx = list.findIndex((t) => t.id === state.currentTrack.id);
    }
    if (idx < 0) return;
    const track = list[idx];
    const nextCandidate = list[idx + 1] || list[idx - 1] || null;
    const deleted = await deleteLocalTrack(track);
    if (deleted) {
      state.selectedKey = nextCandidate ? `library:${nextCandidate.id}` : null;
      if (state.view === 'library') renderCurrentViewList();
    }
    return;
  }

  if (state.view === 'playlist' && state.activePlaylistId) {
    const list = state.playlistTracks || [];
    let idx = list.findIndex((t) => `library:${t.id}` === state.selectedKey);
    if (idx < 0 && state.currentTrack?.kind === 'library') {
      idx = list.findIndex((t) => t.id === state.currentTrack.id);
    }
    if (idx < 0) return;
    const track = list[idx];
    const nextCandidate = list[idx + 1] || list[idx - 1] || null;
    const ok = await confirmDialog('移出歌单', `确定将《${track.title}》从当前歌单移出吗？\n不会删除 /mp3 目录中的歌曲原文件。`);
    if (!ok) return;
    try {
      await apiFetch(`/playlists/${state.activePlaylistId}/tracks/${track.id}`, { method: 'DELETE' });
      showToast(`已从歌单移出：${track.title}`);
      state.selectedKey = nextCandidate ? `library:${nextCandidate.id}` : null;
      await loadPlaylists();
      await loadPlaylistTracks(state.activePlaylistId, $('#searchInput').value);
    } catch (err) {
      showToast('移出失败：' + err.message);
    }
    return;
  }

  if (state.view === 'local') {
    const list = filterLocalTracks($('#searchInput').value);
    let idx = list.findIndex((t) => t.key === state.selectedKey);
    if (idx < 0 && state.currentTrack?.kind === 'local') {
      idx = list.findIndex((t) => t.key === state.currentTrack.key);
    }
    if (idx < 0) return;
    const item = list[idx];
    const nextCandidate = list[idx + 1] || list[idx - 1] || null;
    const ok = await confirmDialog('移除本机临时曲目', `确定从临时播放列表移除《${item.title}》吗？\n不会删除您电脑硬盘上的原文件。`);
    if (!ok) return;
    URL.revokeObjectURL(item.audioUrl);
    state.localTracks = state.localTracks.filter((x) => x.key !== item.key);
    $('#localCountBadge').textContent = String(state.localTracks.length);
    state.selectedKey = nextCandidate ? nextCandidate.key : null;
    renderCurrentViewList();
    showToast(`已移除：${item.title}`);
    return;
  }

  if (state.view === 'downloads') {
    const list = getFilteredDownloadItems();
    const idx = list.findIndex((it) => `dl:${it.queue_type}:${it.id}` === state.selectedKey);
    if (idx < 0) return;
    const item = list[idx];
    const nextCandidate = list[idx + 1] || list[idx - 1] || null;
    const isActive = ['pending', 'searching', 'downloading'].includes(item.status);
    const ok = await confirmDialog(
      isActive ? '取消并删除下载任务' : '删除下载记录',
      `确定从下载队列删除《${item.title || item.name}》吗？\n${isActive ? '将立即中止当前下载并清理临时文件。' : '仅移出下载列表，不影响已入库歌曲。'}`,
    );
    if (!ok) return;
    state.selectedKey = nextCandidate ? `dl:${nextCandidate.queue_type}:${nextCandidate.id}` : null;
    await deleteDownloadItem(item);
  }
}

/**
 * 删除 110 曲库中的单首音频及其配对 .lrc 文件（经自定义深色弹窗确认，回车确认删除）。
 */
async function deleteLocalTrack(track) {
  const ok = await confirmDialog('删除本地曲目', `确定从 110 的 /mp3 目录永久删除：\n${track.file}\n（若存在同名 .lrc 歌词也将一并删除）`);
  if (!ok) return false;
  try {
    await apiFetch(`/library/${track.id}`, { method: 'DELETE' });
    // 若删除的是当前播放曲目，同步清理播放队列与当前播放状态
    const deletedKey = `library:${track.id}`;
    const qIdx = state.queue.findIndex((t) => t.key === deletedKey);
    if (qIdx >= 0) {
      state.queue.splice(qIdx, 1);
      if (qIdx < state.queueIndex) state.queueIndex -= 1;
      else if (qIdx === state.queueIndex) state.queueIndex = Math.min(state.queueIndex, state.queue.length - 1);
      rebuildShuffleOrder(state.queueIndex);
      renderQueueDrawer();
    }
    if (state.currentTrack?.key === deletedKey) {
      audio.pause();
      audio.removeAttribute('src');
      audio.load();
      state.currentTrack = null;
      state.lyricLines = [];
      renderBottomLyricBar(-1);
    }
    showToast(`已删除：${track.title}`);
    await refreshLibrary(state.view === 'library' ? $('#searchInput').value : '');
    await loadPlaylists();
    if (state.activePlaylistId && state.view === 'playlist') await loadPlaylistTracks(state.activePlaylistId);
    return true;
  } catch (err) {
    showToast('删除失败：' + err.message);
    return false;
  }
}

/* =========================================================================
 * Windows / Mac 客户端本机临时播放（零上传 Blob URL + 本地 .lrc 配对与模糊筛选）
 * ========================================================================= */

/**
 * 按编码兼容解码本机拖入的 .lrc 歌词文件（支持 UTF-8 与 GB18030）。
 */
async function readLocalLrcFile(file) {
  const buf = await file.arrayBuffer();
  try {
    return new TextDecoder('utf-8', { fatal: true }).decode(buf);
  } catch {
    try {
      return new TextDecoder('gb18030').decode(buf);
    } catch {
      return new TextDecoder('utf-8').decode(buf);
    }
  }
}

/**
 * 将用户选择或拖入的本机音频与 .lrc 文件按干名配对，加入临时播放列表。
 */
async function addLocalBrowserFiles(fileList) {
  const files = Array.from(fileList || []);
  const audioFiles = [];
  const lrcMap = new Map();
  for (const file of files) {
    const ext = (file.name.split('.').pop() || '').toLowerCase();
    const stem = file.name.slice(0, -(ext.length + 1)).toLowerCase();
    if (ext === 'lrc') {
      lrcMap.set(stem, file);
    } else if (AUDIO_EXTS.has(ext)) {
      audioFiles.push({ file, ext, stem });
    }
  }
  // 先给已存在的本机临时曲目配对新拖入的 .lrc
  let matchedLrc = 0;
  for (const item of state.localTracks) {
    const lrcFile = lrcMap.get(item.stem);
    if (lrcFile) {
      item.rawLrcFile = lrcFile;
      item.lyricText = await readLocalLrcFile(lrcFile);
      item.lyricLines = parseLRC(item.lyricText);
      matchedLrc += 1;
    }
  }
  // 新增本机音频
  let added = 0;
  for (const { file, ext, stem } of audioFiles) {
    const dup = state.localTracks.find((x) => x.file === file.name && x.size_bytes === file.size);
    if (dup) continue;
    const rawStem = file.name.slice(0, -(ext.length + 1));
    let title = rawStem;
    let artist = '本机文件';
    if (rawStem.includes(' - ')) {
      const parts = rawStem.split(' - ');
      title = parts[0].trim() || rawStem;
      artist = parts.slice(1).join(' - ').trim() || '本机文件';
    }
    const lrcFile = lrcMap.get(stem) || null;
    const lyricText = lrcFile ? await readLocalLrcFile(lrcFile) : '';
    state.localTracks.push({
      key: `local:${Date.now()}:${Math.random().toString(16).slice(2)}`,
      stem,
      file: file.name,
      title,
      artist,
      ext,
      size_bytes: file.size,
      audioUrl: URL.createObjectURL(file),
      lyricText,
      lyricLines: parseLRC(lyricText),
      rawFile: file,
      rawLrcFile: lrcFile,
    });
    added += 1;
  }
  $('#localCountBadge').textContent = String(state.localTracks.length);
  if (added || matchedLrc) {
    showToast(`已载入本机音乐 ${added} 首${matchedLrc ? `，配对歌词 ${matchedLrc} 份` : ''}`);
  } else {
    showToast('未发现新增的音频或 .lrc 歌词文件');
  }
  if (state.view === 'local') renderCurrentViewList();
}

/**
 * 递归读取拖放的文件夹中全部文件，支持 Windows 直接整夹拖入。
 */
async function collectDroppedFiles(dataTransfer) {
  const items = Array.from(dataTransfer.items || []);
  const entries = items.map((it) => (it.webkitGetAsEntry ? it.webkitGetAsEntry() : null)).filter(Boolean);
  if (!entries.length) return Array.from(dataTransfer.files || []);
  const out = [];
  const walk = (entry) => new Promise((resolve) => {
    if (entry.isFile) {
      entry.file((f) => { out.push(f); resolve(); }, () => resolve());
    } else if (entry.isDirectory) {
      const reader = entry.createReader();
      const readBatch = () => {
        reader.readEntries(async (batch) => {
          if (!batch.length) { resolve(); return; }
          for (const child of batch) await walk(child);
          readBatch();
        }, () => resolve());
      };
      readBatch();
    } else {
      resolve();
    }
  });
  for (const e of entries) await walk(e);
  return out;
}

/**
 * 对本机临时播放列表执行内存歌名 + 歌词模糊过滤。
 */
function filterLocalTracks(query) {
  const q = (query || '').trim().toLowerCase();
  if (!q) return state.localTracks.map((t) => ({ ...t, matched_lyric: '', matched_time: null }));
  const tokens = q.split(/\s+/).filter(Boolean);
  const out = [];
  for (const item of state.localTracks) {
    const meta = `${item.title} ${item.artist} ${item.file}`.toLowerCase();
    if (tokens.every((tok) => meta.includes(tok))) {
      out.push({ ...item, matched_lyric: '', matched_time: null });
      continue;
    }
    const hitLine = (item.lyricLines || []).find((l) => tokens.every((tok) => l.text.toLowerCase().includes(tok)));
    if (hitLine) {
      out.push({ ...item, matched_lyric: hitLine.text, matched_time: hitLine.time });
    }
  }
  return out;
}

/* =========================================================================
 * 歌单管理（新建、编辑、删除、增删曲目、排序）
 * ========================================================================= */

/**
 * 刷新左侧歌单列表导航。
 */
async function loadPlaylists() {
  try {
    const data = await apiFetch('/playlists');
    state.playlists = data.items || [];
    const ul = $('#playlistNav');
    ul.innerHTML = '';
    if (!state.playlists.length) {
      ul.innerHTML = '<li style="padding:8px 10px;font-size:12px;color:var(--muted-2)">暂无歌单，点上方新建</li>';
      return;
    }
    state.playlists.forEach((pl) => {
      const li = document.createElement('li');
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'nav-item' + (state.view === 'playlist' && state.activePlaylistId === pl.id ? ' active' : '');
      btn.innerHTML = `<span class="pl-name">${esc(pl.name)}</span><span class="nav-badge">${pl.track_count || 0}</span>`;
      btn.onclick = () => switchView('playlist', pl.id);
      btn.oncontextmenu = (e) => openPlaylistContextMenu(e, pl, btn);
      li.appendChild(btn);
      ul.appendChild(li);
    });
  } catch (err) {
    showToast('读取歌单失败：' + err.message);
  }
}

/**
 * 加载指定歌单的曲目列表（支持歌单内歌名/歌词模糊搜索）。
 */
async function loadPlaylistTracks(playlistId, query = '') {
  try {
    const data = await apiFetch(`/playlists/${playlistId}/tracks?q=${encodeURIComponent((query || '').trim())}`);
    state.playlistTracks = data.items || [];
    if (state.view === 'playlist' && state.activePlaylistId === playlistId) {
      $('#viewTitle').textContent = data.playlist.name;
      $('#viewSubtitle').textContent = data.playlist.description || `自定义歌单 · 共 ${data.total} 首`;
      $('#playlistStatus').textContent = query ? `筛选命中 ${state.playlistTracks.length} / ${data.total} 首` : `共 ${data.total} 首`;
      renderCurrentViewList();
    }
  } catch (err) {
    showToast('读取歌单曲目失败：' + err.message);
  }
}

/**
 * 打开新建或编辑歌单弹窗。
 */
function openPlaylistDialog(playlist = null) {
  state.editingPlaylistId = playlist ? playlist.id : null;
  $('#playlistDialogTitle').textContent = playlist ? '编辑歌单' : '新建歌单';
  $('#playlistNameInput').value = playlist ? playlist.name : '';
  $('#playlistDescInput').value = playlist ? (playlist.description || '') : '';
  $('#playlistDialog').showModal();
  $('#playlistNameInput').focus();
}

/**
 * 渲染“设置所属歌单 / 添加进收藏夹”多选弹窗列表。
 */
function renderAddToPlaylistList() {
  const list = $('#addToPlaylistList');
  list.innerHTML = '';
  const isRemote = !!state.pickingRemoteTarget;
  if (isRemote) {
    const favBtn = document.createElement('button');
    favBtn.type = 'button';
    favBtn.className = 'picker-item' + (state.pickingRemoteFavorite ? ' selected' : '');
    favBtn.innerHTML = `<span class="picker-left"><span class="picker-check">${state.pickingRemoteFavorite ? '✓' : ''}</span><span>★ 我的收藏（曲库收藏标记）</span></span><span class="nav-badge">收藏</span>`;
    favBtn.onclick = () => {
      state.pickingRemoteFavorite = !state.pickingRemoteFavorite;
      renderAddToPlaylistList();
    };
    list.appendChild(favBtn);
  }
  if (!state.playlists.length) {
    const tip = document.createElement('div');
    tip.style.cssText = 'padding:12px;color:var(--muted);font-size:12.5px';
    tip.textContent = isRemote
      ? '尚未创建自定义歌单，可直接勾选上方“我的收藏”保存，或点击左下角“+ 新建歌单”。'
      : '尚未创建歌单，请先点击左下角“+ 新建”。';
    list.appendChild(tip);
    return;
  }
  state.playlists.forEach((pl) => {
    const selected = state.pickingPlaylistIds.has(pl.id);
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'picker-item' + (selected ? ' selected' : '');
    btn.innerHTML = `<span class="picker-left"><span class="picker-check">${selected ? '✓' : ''}</span><span>${esc(pl.name)}</span></span><span class="nav-badge">${pl.track_count || 0} 首</span>`;
    btn.onclick = () => {
      if (state.pickingPlaylistIds.has(pl.id)) state.pickingPlaylistIds.delete(pl.id);
      else state.pickingPlaylistIds.add(pl.id);
      renderAddToPlaylistList();
    };
    list.appendChild(btn);
  });
}

/**
 * 打开多选设置单首本地歌曲所属歌单的弹窗（允许一首歌归属多个歌单）。
 */
function openAddToPlaylistDialog(track) {
  state.pickingRemoteTarget = null;
  state.pickingRemoteFavorite = false;
  state.pickingTrackForPlaylist = track;
  state.pickingPlaylistIds = new Set(track.playlist_ids || []);
  $('#addToPlaylistTitle').textContent = `所属歌单 · ${track.title}`;
  $('#saveTrackPlaylistsBtn').textContent = '保存归属';
  renderAddToPlaylistList();
  $('#addToPlaylistDialog').showModal();
}

/**
 * 打开排行榜或在线曲目的“添加进收藏夹”多选弹窗（未下载自动下载，已存在仅改数据库指向关系）。
 */
function openCollectRemoteDialog(target) {
  state.pickingTrackForPlaylist = null;
  state.pickingRemoteTarget = target;
  state.pickingRemoteFavorite = state.playlists.length === 0;
  state.pickingPlaylistIds = new Set();
  $('#addToPlaylistTitle').textContent = `添加进收藏夹 · ${target.songName}`;
  $('#saveTrackPlaylistsBtn').textContent = '确认添加';
  renderAddToPlaylistList();
  $('#addToPlaylistDialog').showModal();
}

/**
 * 渲染歌曲信息弹窗内的多歌单勾选标签。
 */
function renderTrackInfoPlaylists() {
  const box = $('#trackInfoPlaylists');
  box.innerHTML = '';
  if (!state.playlists.length) {
    box.innerHTML = '<span style="font-size:12px;color:var(--muted-2)">暂无歌单，可在左侧新建</span>';
    return;
  }
  state.playlists.forEach((pl) => {
    const selected = state.editingTrackPlaylistIds.has(pl.id);
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'src-chip' + (selected ? ' selected' : '');
    btn.textContent = (selected ? '✓ ' : '') + pl.name;
    btn.onclick = () => {
      if (state.editingTrackPlaylistIds.has(pl.id)) state.editingTrackPlaylistIds.delete(pl.id);
      else state.editingTrackPlaylistIds.add(pl.id);
      renderTrackInfoPlaylists();
    };
    box.appendChild(btn);
  });
}

/**
 * 打开歌曲总表详情与编辑弹窗（可修改歌名、歌手、专辑、标签、备注、收藏与多歌单归属）。
 */
async function openTrackInfoDialog(track) {
  let detail = track;
  try {
    detail = await apiFetch(`/library/${track.id}`);
  } catch {
    // 回退使用列表已有字段
  }
  state.editingTrackInfo = detail;
  state.editingTrackFavorite = !!detail.favorite;
  state.editingTrackPlaylistIds = new Set(detail.playlist_ids || []);
  $('#trackInfoTitle').textContent = `歌曲信息 · ${detail.title}`;
  const tech = [
    detail.file,
    detail.bitrate_kbps ? `${detail.bitrate_kbps} kbps` : '',
    detail.sample_rate_hz ? `${(detail.sample_rate_hz / 1000).toFixed(1)} kHz` : '',
    `播放 ${detail.play_count || 0} 次`,
    detail.last_played_at ? `最近 ${detail.last_played_at}` : '',
    detail.lyric_source ? `歌词源:${detail.lyric_source}` : '',
  ].filter(Boolean).join(' · ');
  $('#trackInfoMeta').textContent = tech;
  $('#trackTitleInput').value = detail.title || '';
  $('#trackArtistInput').value = detail.artist === '未知艺人' ? '' : (detail.artist || '');
  $('#trackAlbumInput').value = detail.album || '';
  $('#trackTagsInput').value = detail.tags || '';
  $('#trackNoteInput').value = detail.note || '';
  $('#trackFavToggleBtn').textContent = state.editingTrackFavorite ? '★ 已收藏' : '☆ 收藏';
  $('#trackFavToggleBtn').classList.toggle('active', state.editingTrackFavorite);
  renderTrackInfoPlaylists();
  $('#trackInfoDialog').showModal();
}

/**
 * 快速切换单首歌曲的收藏状态并刷新视图。
 */
async function toggleTrackFavorite(track) {
  try {
    const updated = await apiFetch(`/library/${track.id}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ favorite: !track.favorite }),
    });
    track.favorite = updated.favorite;
    showToast(updated.favorite ? `已收藏《${track.title}》` : `已取消收藏《${track.title}》`);
    if (state.view === 'library') await refreshLibrary($('#searchInput').value);
    else if (state.view === 'playlist' && state.activePlaylistId) await loadPlaylistTracks(state.activePlaylistId, $('#searchInput').value);
  } catch (err) {
    showToast('更新收藏状态失败：' + err.message);
  }
}

/**
 * 调整歌单内单首曲目上下位置并持久化。
 */
async function movePlaylistTrack(index, delta) {
  const target = index + delta;
  if (target < 0 || target >= state.playlistTracks.length) return;
  const ids = state.playlistTracks.map((t) => t.id);
  [ids[index], ids[target]] = [ids[target], ids[index]];
  try {
    await apiFetch(`/playlists/${state.activePlaylistId}/order`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ track_ids: ids }),
    });
    await loadPlaylistTracks(state.activePlaylistId, $('#searchInput').value);
  } catch (err) {
    showToast('调整排序失败：' + err.message);
  }
}

/* =========================================================================
 * 视图切换与主列表统一渲染
 * ========================================================================= */

/**
 * 切换左侧四个主视图（在线搜索 / 110 本地曲库 / 本机临时播放 / 自定义歌单）。
 */
function switchView(view, playlistId = null) {
  state.view = view;
  state.activePlaylistId = view === 'playlist' ? playlistId : null;
  state.selectedKey = null;
  $('#lyricsStage').hidden = true;
  closeMobileSidebar();

  document.querySelectorAll('.sidebar .nav-item[data-view]').forEach((btn) => {
    btn.classList.toggle('active', btn.dataset.view === view);
  });
  $('#onlineToolbar').hidden = view !== 'online';
  $('#libraryToolbar').hidden = view !== 'library';
  $('#localToolbar').hidden = view !== 'local';
  $('#playlistToolbar').hidden = view !== 'playlist';
  $('#downloadsToolbar').hidden = view !== 'downloads';
  $('#localDropzone').hidden = view !== 'local';

  if (view === 'online') {
    $('#viewTitle').textContent = state.onlineSearchActive ? '首页 · 在线搜索' : '首页';
    $('#viewSubtitle').textContent = '酷我 & 网易云热门榜单 · 46 免登录纯音频源 · 国内直连跳过代理';
    $('#searchInput').placeholder = state.searchMode === 'lyric' ? '输入记得的一句歌词，反查歌名并自动搜播…' : '输入歌名或歌手，多源流式搜索…';
    $('#searchSubmitBtn').textContent = '搜索';
    $('#backToChartsBtn').hidden = !state.onlineSearchActive;
  } else if (view === 'library') {
    $('#viewTitle').textContent = '110 本地曲库';
    $('#viewSubtitle').textContent = '目录 /mp3 平铺只存歌曲与歌词 · 支持歌名/歌词/错字/拼音模糊搜索';
    $('#searchInput').placeholder = '模糊搜索歌名、歌手、歌词片段、拼音或首字母（如 qhc）…';
    $('#searchSubmitBtn').textContent = '筛选';
    refreshLibrary($('#searchInput').value);
  } else if (view === 'local') {
    $('#viewTitle').textContent = '本机临时播放';
    $('#viewSubtitle').textContent = 'Windows / Mac 本机文件零上传播放 · 自动配对同名 .lrc';
    $('#searchInput').placeholder = '搜索本机已导入的歌名或歌词片段…';
    $('#searchSubmitBtn').textContent = '筛选';
  } else if (view === 'downloads') {
    $('#viewTitle').textContent = '下载管理';
    $('#viewSubtitle').textContent = '统一展示所有手动/榜单下载任务与 MP3 后台自动高品升级队列，支持单条删除与批量清理';
    $('#searchInput').placeholder = '在下载队列中按歌名/歌手筛选…';
    $('#searchSubmitBtn').textContent = '刷新';
    refreshDownloadQueues(false);
  } else if (view === 'playlist') {
    $('#searchInput').placeholder = '在当前歌单内模糊搜索歌名或歌词…';
    $('#searchSubmitBtn').textContent = '筛选';
    loadPlaylistTracks(playlistId, $('#searchInput').value);
  }
  loadPlaylists();
  renderLyricCandidates();
  renderCurrentViewList();
}

/**
 * 渲染当前激活视图的曲目列表。
 */
function renderCurrentViewList() {
  const ul = $('#trackList');
  const head = $('#trackHead');
  const empty = $('#emptyState');
  const chartsBox = $('#chartsSection');
  const dlBox = $('#downloadsSection');
  ul.innerHTML = '';

  const showCharts = state.view === 'online' && !state.onlineSearchActive;
  const showDownloads = state.view === 'downloads';
  if (chartsBox) chartsBox.hidden = !showCharts;
  if (dlBox) dlBox.hidden = !showDownloads;
  $('#backToChartsBtn').hidden = !(state.view === 'online' && state.onlineSearchActive);
  if (showCharts) {
    head.hidden = true;
    empty.hidden = true;
    renderChartsGrid();
    return;
  }
  if (showDownloads) {
    head.hidden = true;
    renderDownloadsPage();
    return;
  }

  let items = [];
  let kind = state.view;
  if (state.view === 'online') {
    items = state.onlineTracks;
  } else if (state.view === 'library') {
    items = state.libraryTracks;
  } else if (state.view === 'local') {
    items = filterLocalTracks($('#searchInput').value);
  } else if (state.view === 'playlist') {
    items = state.playlistTracks;
    kind = 'library';
  }

  head.hidden = items.length === 0;
  empty.hidden = items.length > 0;
  if (!items.length) {
    if (state.view === 'online') {
      $('#emptyTitle').textContent = '输入歌名、歌手或歌词片段开始搜索';
      $('#emptySub').textContent = `默认开启 4 个国内免登录源，可点击“选择音乐源”从 ${state.sourcesMeta.sources.length || 46} 个免登录源中自由勾选（单次最多 10 源）。`;
    } else if (state.view === 'library') {
      $('#emptyTitle').textContent = $('#searchInput').value.trim() ? '未模糊匹配到曲目' : '110 本地曲库暂无歌曲';
      $('#emptySub').textContent = '可点击上方“上传歌曲 / 歌词”或从在线搜索下载到 110，也可直接往 /mp3 拷入歌曲后点击“扫描 /mp3 目录”。';
    } else if (state.view === 'local') {
      $('#emptyTitle').textContent = '暂未导入本机音频';
      $('#emptySub').textContent = '直接拖拽 Windows/Mac 硬盘上的音频和同名 .lrc 歌词到上方区域，即可零上传立即播放。';
    } else {
      $('#emptyTitle').textContent = '该歌单还没有曲目';
      $('#emptySub').textContent = '前往“110 本地曲库”点击任意歌曲右侧的“+歌单”即可加入。';
    }
    return;
  }

  const playableAll = items.map((item) => toPlayableTrack(kind, item));
  items.forEach((item, idx) => {
    const p = playableAll[idx];
    const li = document.createElement('li');
    li.className = 'track-row'
      + (state.currentTrack?.key === p.key ? ' playing' : '')
      + (state.selectedKey === p.key ? ' selected' : '');
    li.dataset.key = p.key;

    const tags = [];
    if (p.lossless) tags.push('<span class="tag lossless">无损</span>');
    else if (p.ext) tags.push(`<span class="tag">${esc(p.ext.toUpperCase())}</span>`);
    if (item.has_lyric || (item.lyricLines && item.lyricLines.length)) tags.push('<span class="tag lrc">词</span>');

    const matchHtml = item.matched_lyric
      ? `<button type="button" class="match-snippet" title="点击从该句歌词起播">♪ ${esc(item.matched_lyric)}${item.matched_time !== null && item.matched_time !== undefined ? ' · ' + fmtTime(item.matched_time) : ''}</button>`
      : '';
    const playlistsHtml = (kind === 'library' && Array.isArray(item.playlists) && item.playlists.length)
      ? `<div class="track-playlists">${item.playlists.map((pl) => `<button type="button" class="pl-tag" data-pl-id="${pl.id}" title="打开歌单「${esc(pl.name)}」">${esc(pl.name)}</button>`).join('')}</div>`
      : '';

    const metaParts = [item.duration || '', item.file_size || fmtBytes(item.size_bytes)];
    if (kind === 'library' && item.play_count > 0) metaParts.push(`${item.play_count}次`);
    const metaText = metaParts.filter(Boolean).join(' · ') || '—';
    const srcText = state.view === 'online' ? (item.source || '') : (item.source || (state.view === 'local' ? '本机' : '本地'));

    li.innerHTML = `
      <span class="track-idx">${idx + 1}</span>
      <div class="track-main">
        <div class="track-title"><span>${esc(p.title)}</span>${tags.join('')}</div>
        <div class="track-artist">${esc(p.artist)}${item.tags ? ` · ${esc(item.tags)}` : ''}</div>
        ${playlistsHtml}
        ${matchHtml}
      </div>
      <div class="col-album">${esc(p.album || '—')}</div>
      <div class="col-meta">${esc(metaText)}</div>
      <div class="col-source"><span class="tag">${esc(srcText)}</span></div>
      <div class="col-actions"></div>
    `;

    li.onclick = () => selectListRow(p.key, li);
    li.ondblclick = () => { selectListRow(p.key, li); playFromList(playableAll, idx); };
    if (state.view === 'online') {
      li.oncontextmenu = (e) => {
        selectListRow(p.key, li);
        openTrackContextMenu(e, {
          kind: 'online',
          token: item.token,
          songName: item.song_name,
          singers: item.singers || '未知艺人',
          playable: p,
          playableList: playableAll,
          idx,
          rowEl: li,
        });
      };
    } else if (state.view === 'library') {
      li.oncontextmenu = (e) => {
        selectListRow(p.key, li);
        openTrackContextMenu(e, {
          kind: 'library',
          songName: item.title,
          singers: item.artist || '未知艺人',
          track: item,
          playable: p,
          playableList: playableAll,
          idx,
          rowEl: li,
        });
      };
    } else if (state.view === 'playlist') {
      li.oncontextmenu = (e) => {
        selectListRow(p.key, li);
        openTrackContextMenu(e, {
          kind: 'playlist',
          songName: item.title,
          singers: item.artist || '未知艺人',
          track: item,
          playable: p,
          playableList: playableAll,
          idx,
          playlistIndex: idx,
          playlistTotal: items.length,
          rowEl: li,
        });
      };
    } else if (state.view === 'local') {
      li.oncontextmenu = (e) => {
        selectListRow(p.key, li);
        openTrackContextMenu(e, {
          kind: 'local',
          songName: item.title,
          singers: item.artist || '本机文件',
          localItem: item,
          playable: p,
          playableList: playableAll,
          idx,
          rowEl: li,
        });
      };
    }
    li.querySelectorAll('.pl-tag').forEach((tagBtn) => {
      tagBtn.onclick = (e) => {
        e.stopPropagation();
        switchView('playlist', Number(tagBtn.dataset.plId));
      };
    });
    const snippetBtn = li.querySelector('.match-snippet');
    if (snippetBtn) {
      snippetBtn.onclick = (e) => {
        e.stopPropagation();
        const seek = Number.isFinite(item.matched_time) ? Math.max(0, item.matched_time - 0.5) : null;
        playFromList(playableAll, idx, seek);
      };
    }

    const actions = li.querySelector('.col-actions');
    const mkBtn = (label, cls, fn, title = '') => {
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'act-btn' + (cls ? ' ' + cls : '');
      b.textContent = label;
      if (title) b.title = title;
      b.onclick = (e) => { e.stopPropagation(); fn(); };
      actions.appendChild(b);
    };

    mkBtn('播放', 'primary', () => playFromList(playableAll, idx));
    mkBtn('+队列', '', () => appendToQueue(p), '加入当前播放队列');

    if (state.view === 'online') {
      mkBtn('下载', '', () => startOnlineDownload(item.token, `${item.song_name} - ${item.singers}`), '下载到 110 /mp3 并自动保存歌词');
    } else if (state.view === 'library') {
      mkBtn(item.favorite ? '★' : '☆', item.favorite ? 'fav-on' : '', () => toggleTrackFavorite(item), item.favorite ? '取消收藏' : '收藏歌曲');
      mkBtn('歌单', '', () => openAddToPlaylistDialog(item), '多选设置该歌曲所属歌单');
      mkBtn('信息', '', () => openTrackInfoDialog(item), '查看或编辑歌曲信息');
      if (!item.has_lyric) mkBtn('补词', '', () => fetchLyricForLocalTrack(item), '免登录在线补全 .lrc 歌词');
      else mkBtn('歌词', '', () => openLyricEditor(item), '查看或替换 .lrc 歌词');
      mkBtn('删除', 'danger', () => deleteLocalTrack(item));
    } else if (state.view === 'playlist') {
      mkBtn('歌单', '', () => openAddToPlaylistDialog(item), '调整该歌曲所属的多个歌单');
      mkBtn('信息', '', () => openTrackInfoDialog(item), '查看或编辑歌曲信息');
      if (idx > 0) mkBtn('↑', '', () => movePlaylistTrack(idx, -1), '上移');
      if (idx < items.length - 1) mkBtn('↓', '', () => movePlaylistTrack(idx, 1), '下移');
      mkBtn('移出', 'danger', async () => {
        await apiFetch(`/playlists/${state.activePlaylistId}/tracks/${item.id}`, { method: 'DELETE' });
        showToast('已从歌单移除');
        await loadPlaylists();
        await loadPlaylistTracks(state.activePlaylistId, $('#searchInput').value);
      });
    } else if (state.view === 'local') {
      mkBtn('存至110', '', async () => {
        const up = [item.rawFile];
        if (item.rawLrcFile) up.push(item.rawLrcFile);
        await uploadFilesToServer(up);
      }, '将这首本机歌曲（及配对歌词）持久化上传至 110 /mp3');
      mkBtn('移除', 'danger', () => {
        URL.revokeObjectURL(item.audioUrl);
        state.localTracks = state.localTracks.filter((x) => x.key !== item.key);
        $('#localCountBadge').textContent = String(state.localTracks.length);
        renderCurrentViewList();
      });
    }

    ul.appendChild(li);
  });
}

/**
 * 重绘右侧播放队列抽屉。
 */
function renderQueueDrawer() {
  $('#queueCount').textContent = String(state.queue.length);
  const ul = $('#queueList');
  ul.innerHTML = '';
  if (!state.queue.length) {
    ul.innerHTML = '<li style="padding:20px;text-align:center;color:var(--muted-2);font-size:13px">当前播放队列为空</li>';
    return;
  }
  state.queue.forEach((track, idx) => {
    const li = document.createElement('li');
    li.className = 'drawer-item' + (idx === state.queueIndex ? ' active' : '');
    li.innerHTML = `
      <div class="drawer-row">
        <span class="drawer-name">${esc(track.title)}</span>
        <div>
          <button type="button" class="mini-btn q-play">播放</button>
          <button type="button" class="mini-btn q-del">✕</button>
        </div>
      </div>
      <div class="drawer-sub">${esc(track.artist)} · ${esc(track.source)}</div>
    `;
    li.querySelector('.q-play').onclick = () => {
      state.queueIndex = idx;
      loadAndPlayTrack(track);
    };
    li.querySelector('.q-del').onclick = () => {
      state.queue.splice(idx, 1);
      if (idx < state.queueIndex) state.queueIndex -= 1;
      else if (idx === state.queueIndex) state.queueIndex = Math.min(state.queueIndex, state.queue.length - 1);
      rebuildShuffleOrder(state.queueIndex);
      renderQueueDrawer();
    };
    li.ondblclick = () => {
      state.queueIndex = idx;
      loadAndPlayTrack(track);
    };
    li.oncontextmenu = (e) => {
      const ctx = buildContextTargetFromPlayable(track, {
        inQueue: true,
        rowEl: li,
        onPlay: () => {
          state.queueIndex = idx;
          loadAndPlayTrack(track);
        },
        onRemoveFromQueue: () => {
          state.queue.splice(idx, 1);
          if (idx < state.queueIndex) state.queueIndex -= 1;
          else if (idx === state.queueIndex) state.queueIndex = Math.min(state.queueIndex, state.queue.length - 1);
          rebuildShuffleOrder(state.queueIndex);
          renderQueueDrawer();
        },
      });
      if (ctx) openTrackContextMenu(e, ctx);
    };
    ul.appendChild(li);
  });
}

/* =========================================================================
 * 进度条与音量滑块拖动、全局事件绑定
 * ========================================================================= */

/**
 * 为自定义滑块轨道绑定鼠标与触摸拖拽回调。
 */
function bindSlider(trackEl, onRatio) {
  let dragging = false;
  const apply = (ev) => {
    const rect = trackEl.getBoundingClientRect();
    const clientX = ev.touches ? ev.touches[0].clientX : ev.clientX;
    const ratio = Math.min(1, Math.max(0, (clientX - rect.left) / Math.max(rect.width, 1)));
    onRatio(ratio);
  };
  const down = (ev) => { dragging = true; apply(ev); ev.preventDefault(); };
  trackEl.addEventListener('mousedown', down);
  trackEl.addEventListener('touchstart', down, { passive: false });
  window.addEventListener('mousemove', (ev) => { if (dragging) apply(ev); });
  window.addEventListener('touchmove', (ev) => { if (dragging) apply(ev); }, { passive: false });
  window.addEventListener('mouseup', () => { dragging = false; });
  window.addEventListener('touchend', () => { dragging = false; });
}

/**
 * 设置音频音量并同步 UI 与本地持久化记忆。
 */
function setVolume(vol) {
  const v = Math.min(1, Math.max(0, vol));
  state.volume = v;
  state.muted = v === 0;
  audio.volume = v;
  $('#volFill').style.width = `${v * 100}%`;
  $('#muteBtn').textContent = state.muted ? '🔇' : '🔊';
  localStorage.setItem('music_volume', String(v));
}

/**
 * 展开/收起纯歌词沉浸播放视图。
 */
function toggleLyricsStage(forceOpen = null) {
  const stage = $('#lyricsStage');
  const nextOpen = forceOpen === null ? stage.hidden : !!forceOpen;
  stage.hidden = !nextOpen;
  $('#lyricQuickBtn').classList.toggle('active', nextOpen);
  if (nextOpen) syncActiveLyric(audio.currentTime || 0, true);
}

/**
 * 移动端收起左侧抽屉。
 */
function closeMobileSidebar() {
  $('#sidebar').classList.remove('open');
  $('#sidebarMask').hidden = true;
}

/**
 * 初始化绑定全部按钮、弹窗、键盘快捷键与音频事件。
 */
function initEvents() {
  // 侧边导航
  document.querySelectorAll('.sidebar .nav-item[data-view]').forEach((btn) => {
    btn.onclick = () => switchView(btn.dataset.view);
  });
  $('#openSidebarBtn').onclick = () => { $('#sidebar').classList.add('open'); $('#sidebarMask').hidden = false; };
  $('#closeSidebarBtn').onclick = closeMobileSidebar;
  $('#sidebarMask').onclick = closeMobileSidebar;

  // 搜索提交与本地实时防抖过滤
  $('#searchForm').addEventListener('submit', (e) => {
    e.preventDefault();
    if (state.view === 'online') {
      const kw = $('#searchInput').value.trim();
      if (!kw) {
        state.onlineSearchActive = false;
        $('#viewTitle').textContent = '首页';
        renderLyricCandidates();
        renderCurrentViewList();
        return;
      }
      state.onlineSearchActive = true;
      $('#viewTitle').textContent = '首页 · 在线搜索';
      $('#backToChartsBtn').hidden = false;
      renderCurrentViewList();
      runOnlineSearch();
    }
    else if (state.view === 'library') refreshLibrary($('#searchInput').value);
    else if (state.view === 'local') renderCurrentViewList();
    else if (state.view === 'downloads') refreshDownloadQueues(false);
    else if (state.view === 'playlist' && state.activePlaylistId) loadPlaylistTracks(state.activePlaylistId, $('#searchInput').value);
  });
  $('#backToChartsBtn').onclick = () => {
    if (state.searchES) { state.searchES.close(); state.searchES = null; $('#searchSubmitBtn').disabled = false; }
    state.onlineSearchActive = false;
    state.onlineTracks = [];
    state.lyricCandidates = [];
    $('#searchInput').value = '';
    $('#clearSearchBtn').hidden = true;
    $('#onlineStatus').textContent = '';
    $('#viewTitle').textContent = '首页';
    renderLyricCandidates();
    renderCurrentViewList();
  };
  $('#refreshChartsBtn').onclick = refreshChartsManual;
  $('#searchInput').addEventListener('input', () => {
    const val = $('#searchInput').value;
    $('#clearSearchBtn').hidden = !val;
    if (state.view === 'library' || state.view === 'playlist') {
      clearTimeout(state.libraryQueryTimer);
      state.libraryQueryTimer = setTimeout(() => {
        if (state.view === 'library') refreshLibrary(val);
        else if (state.activePlaylistId) loadPlaylistTracks(state.activePlaylistId, val);
      }, 220);
    } else if (state.view === 'local') {
      renderCurrentViewList();
    } else if (state.view === 'downloads') {
      renderDownloadsPage();
    }
  });
  $('#clearSearchBtn').onclick = () => {
    $('#searchInput').value = '';
    $('#clearSearchBtn').hidden = true;
    if (state.view === 'online') $('#backToChartsBtn').click();
    else if (state.view === 'library') refreshLibrary('');
    else if (state.view === 'local') renderCurrentViewList();
    else if (state.view === 'downloads') renderDownloadsPage();
    else if (state.view === 'playlist' && state.activePlaylistId) loadPlaylistTracks(state.activePlaylistId, '');
  };

  // 在线搜歌名 / 按歌词找歌切换
  document.querySelectorAll('[data-search-mode]').forEach((btn) => {
    btn.onclick = () => {
      state.searchMode = btn.dataset.searchMode;
      document.querySelectorAll('[data-search-mode]').forEach((b) => b.classList.toggle('active', b === btn));
      if (state.view === 'online') {
        $('#searchInput').placeholder = state.searchMode === 'lyric' ? '输入记得的一句歌词，反查歌名并自动搜播…' : '输入歌名或歌手，多源流式搜索…';
      }
    };
  });

  // 50 源选择器弹窗
  $('#openSourcePickerBtn').onclick = openSourceDialog;
  $('#closeSourceDialogBtn').onclick = () => $('#sourceDialog').close();
  $('#confirmSourcesBtn').onclick = () => $('#sourceDialog').close();
  $('#sourceFilterInput').oninput = (e) => renderSourceDialogGroups(e.target.value);
  $('#resetDefaultSourcesBtn').onclick = () => {
    state.selectedSources = (state.sourcesMeta.default_sources || []).slice();
    renderQuickSources();
    renderSourceDialogGroups($('#sourceFilterInput').value);
  };
  $('#clearSourcesBtn').onclick = () => {
    const first = state.sourcesMeta.default_sources?.[0] || state.sourcesMeta.sources?.[0]?.id;
    state.selectedSources = first ? [first] : [];
    renderQuickSources();
    renderSourceDialogGroups($('#sourceFilterInput').value);
    showToast('已保留 1 个默认源');
  };

  // 110 本地曲库上传、收藏筛选与扫描
  $('#uploadTriggerBtn').onclick = () => $('#uploadFilesInput').click();
  $('#uploadFolderTriggerBtn').onclick = () => $('#uploadFolderInput').click();
  $('#uploadFilesInput').onchange = (e) => { uploadFilesToServer(e.target.files); e.target.value = ''; };
  $('#uploadFolderInput').onchange = (e) => { uploadFilesToServer(e.target.files); e.target.value = ''; };
  $('#replaceTrackAudioInput').onchange = (e) => {
    const file = e.target.files?.[0];
    const targetTrack = state.replacingTrack;
    state.replacingTrack = null;
    e.target.value = '';
    if (file && targetTrack) replaceTrackAudioOnServer(targetTrack, file);
  };
  $('#scanLibraryBtn').onclick = scanLibrary;
  $('#favOnlyBtn').onclick = () => {
    state.libraryFavOnly = !state.libraryFavOnly;
    $('#favOnlyBtn').classList.toggle('active', state.libraryFavOnly);
    refreshLibrary($('#searchInput').value);
  };
  $('#playAllLibraryBtn').onclick = () => {
    if (!state.libraryTracks.length) return showToast('曲库为空');
    playFromList(state.libraryTracks.map((t) => toPlayableTrack('library', t)), 0);
  };

  // 本机临时播放文件/文件夹选择与拖拽
  $('#pickLocalFilesBtn').onclick = () => $('#localFilesInput').click();
  $('#pickLocalFolderBtn').onclick = () => $('#localFolderInput').click();
  $('#localFilesInput').onchange = (e) => { addLocalBrowserFiles(e.target.files); e.target.value = ''; };
  $('#localFolderInput').onchange = (e) => { addLocalBrowserFiles(e.target.files); e.target.value = ''; };
  $('#playAllLocalBtn').onclick = () => {
    const list = filterLocalTracks($('#searchInput').value);
    if (!list.length) return showToast('临时列表为空');
    playFromList(list.map((t) => toPlayableTrack('local', t)), 0);
  };
  $('#clearLocalBtn').onclick = async () => {
    if (!state.localTracks.length) return;
    const ok = await confirmDialog('清空本机临时列表', '仅清除当前网页中的临时播放条目，不会删除您电脑硬盘上的原文件。');
    if (!ok) return;
    state.localTracks.forEach((t) => URL.revokeObjectURL(t.audioUrl));
    state.localTracks = [];
    $('#localCountBadge').textContent = '0';
    renderCurrentViewList();
  };

  const dz = $('#localDropzone');
  ['dragenter', 'dragover'].forEach((evt) => {
    dz.addEventListener(evt, (e) => { e.preventDefault(); dz.classList.add('dragover'); });
  });
  ['dragleave', 'drop'].forEach((evt) => {
    dz.addEventListener(evt, (e) => { e.preventDefault(); dz.classList.remove('dragover'); });
  });
  dz.addEventListener('drop', async (e) => {
    const files = await collectDroppedFiles(e.dataTransfer);
    await addLocalBrowserFiles(files);
  });

  // 歌单弹窗与多选归属、歌曲信息弹窗操作
  $('#newPlaylistBtn').onclick = () => { state.reopenCollectAfterCreate = false; openPlaylistDialog(null); };
  $('#quickCreatePlBtn').onclick = () => {
    state.reopenCollectAfterCreate = !!state.pickingRemoteTarget;
    $('#addToPlaylistDialog').close();
    openPlaylistDialog(null);
  };
  $('#closePlaylistDialogBtn').onclick = () => { state.reopenCollectAfterCreate = false; state.pickingRemoteTarget = null; $('#playlistDialog').close(); };
  $('#cancelPlaylistDialogBtn').onclick = () => { state.reopenCollectAfterCreate = false; state.pickingRemoteTarget = null; $('#playlistDialog').close(); };
  $('#closeAddPlDialogBtn').onclick = () => { state.pickingRemoteTarget = null; $('#addToPlaylistDialog').close(); };
  $('#cancelAddPlBtn').onclick = () => { state.pickingRemoteTarget = null; $('#addToPlaylistDialog').close(); };
  $('#saveTrackPlaylistsBtn').onclick = async () => {
    if (state.pickingRemoteTarget) {
      const target = state.pickingRemoteTarget;
      const playlistIds = Array.from(state.pickingPlaylistIds);
      const favorite = !!state.pickingRemoteFavorite;
      if (!playlistIds.length && !favorite) {
        showToast('请至少选择一个歌单或勾选“我的收藏”');
        return;
      }
      state.pickingRemoteTarget = null;
      $('#addToPlaylistDialog').close();
      await collectRemoteTrack(target, { playlistIds, favorite });
      return;
    }
    const track = state.pickingTrackForPlaylist;
    if (!track) return;
    try {
      const res = await apiFetch(`/library/${track.id}/playlists`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ playlist_ids: Array.from(state.pickingPlaylistIds) }),
      });
      track.playlist_ids = res.playlist_ids;
      track.playlists = res.playlists;
      $('#addToPlaylistDialog').close();
      showToast(`已更新《${track.title}》所属歌单（共 ${res.playlist_ids.length} 个）`);
      await loadPlaylists();
      if (state.view === 'library') await refreshLibrary($('#searchInput').value);
      else if (state.view === 'playlist' && state.activePlaylistId) await loadPlaylistTracks(state.activePlaylistId, $('#searchInput').value);
    } catch (err) {
      showToast('保存歌单归属失败：' + err.message);
    }
  };
  $('#closeTrackInfoBtn').onclick = () => $('#trackInfoDialog').close();
  $('#cancelTrackInfoBtn').onclick = () => $('#trackInfoDialog').close();
  $('#trackFavToggleBtn').onclick = () => {
    state.editingTrackFavorite = !state.editingTrackFavorite;
    $('#trackFavToggleBtn').textContent = state.editingTrackFavorite ? '★ 已收藏' : '☆ 收藏';
    $('#trackFavToggleBtn').classList.toggle('active', state.editingTrackFavorite);
  };
  $('#trackInfoForm').onsubmit = async (e) => {
    e.preventDefault();
    const track = state.editingTrackInfo;
    if (!track) return;
    try {
      const updated = await apiFetch(`/library/${track.id}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          title: $('#trackTitleInput').value.trim(),
          artist: $('#trackArtistInput').value.trim(),
          album: $('#trackAlbumInput').value.trim(),
          tags: $('#trackTagsInput').value.trim(),
          note: $('#trackNoteInput').value.trim(),
          favorite: state.editingTrackFavorite,
          playlist_ids: Array.from(state.editingTrackPlaylistIds),
        }),
      });
      $('#trackInfoDialog').close();
      showToast(`已保存《${updated.title}》信息`);
      await loadPlaylists();
      if (state.view === 'library') await refreshLibrary($('#searchInput').value);
      else if (state.view === 'playlist' && state.activePlaylistId) await loadPlaylistTracks(state.activePlaylistId, $('#searchInput').value);
    } catch (err) {
      showToast('保存歌曲信息失败：' + err.message);
    }
  };
  $('#uploadToPlaylistBtn').onclick = () => $('#uploadPlaylistFilesInput').click();
  $('#uploadPlaylistFilesInput').onchange = (e) => {
    uploadFilesToServer(e.target.files, state.activePlaylistId);
    e.target.value = '';
  };
  $('#playlistForm').onsubmit = async (e) => {
    e.preventDefault();
    const name = $('#playlistNameInput').value.trim();
    const description = $('#playlistDescInput').value.trim();
    if (!name) return;
    try {
      if (state.editingPlaylistId) {
        await apiFetch(`/playlists/${state.editingPlaylistId}`, {
          method: 'PATCH',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ name, description }),
        });
        showToast('歌单已更新');
      } else {
        const created = await apiFetch('/playlists', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ name, description }),
        });
        showToast(`已创建歌单「${created.name}」`);
        if (state.reopenCollectAfterCreate && state.pickingRemoteTarget) {
          state.reopenCollectAfterCreate = false;
          $('#playlistDialog').close();
          await loadPlaylists();
          state.pickingPlaylistIds.add(created.id);
          renderAddToPlaylistList();
          $('#addToPlaylistDialog').showModal();
          return;
        }
      }
      state.reopenCollectAfterCreate = false;
      $('#playlistDialog').close();
      await loadPlaylists();
      if (state.view === 'playlist' && state.activePlaylistId) await loadPlaylistTracks(state.activePlaylistId);
    } catch (err) {
      showToast(err.message);
    }
  };
  $('#playAllPlaylistBtn').onclick = () => {
    if (!state.playlistTracks.length) return showToast('歌单暂无曲目');
    playFromList(state.playlistTracks.map((t) => toPlayableTrack('library', t)), 0);
  };
  $('#renamePlaylistBtn').onclick = () => {
    const pl = state.playlists.find((p) => p.id === state.activePlaylistId);
    if (pl) openPlaylistDialog(pl);
  };
  $('#deletePlaylistBtn').onclick = async () => {
    const pl = state.playlists.find((p) => p.id === state.activePlaylistId);
    if (!pl) return;
    const ok = await confirmDialog('删除歌单', `确定删除歌单「${pl.name}」吗？\n不会删除 /mp3 目录下的歌曲原文件。`);
    if (!ok) return;
    try {
      await apiFetch(`/playlists/${pl.id}`, { method: 'DELETE' });
      showToast(`已删除歌单「${pl.name}」`);
      switchView('library');
    } catch (err) {
      showToast(err.message);
    }
  };

  // 歌词编辑器弹窗
  $('#closeLyricEditorBtn').onclick = () => $('#lyricEditorDialog').close();
  $('#cancelLyricEditorBtn').onclick = () => $('#lyricEditorDialog').close();
  $('#importLrcFileBtn').onclick = () => $('#importLrcFileInput').click();
  $('#importLrcFileInput').onchange = async (e) => {
    const f = e.target.files?.[0];
    if (f) $('#lyricTextarea').value = await readLocalLrcFile(f);
    e.target.value = '';
  };
  $('#saveLyricEditorBtn').onclick = async () => {
    const t = state.editingLyricTrack;
    if (!t) return;
    try {
      await apiFetch(`/library/${t.id}/lyric`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ lyric: $('#lyricTextarea').value }),
      });
      $('#lyricEditorDialog').close();
      showToast('歌词已保存并更新模糊索引');
      await refreshLibrary(state.view === 'library' ? $('#searchInput').value : '');
      if (state.currentTrack?.key === `library:${t.id}`) await loadLyricsForTrack(state.currentTrack);
    } catch (err) {
      showToast('保存歌词失败：' + err.message);
    }
  };

  // 最下方双行实时歌词条与纯歌词页快捷操作
  $('#bottomLyricBar').onclick = () => toggleLyricsStage();
  $('#toggleStageBtn').onclick = () => toggleLyricsStage();
  $('#lyricQuickBtn').onclick = () => toggleLyricsStage();
  $('#closeStageBtn').onclick = () => toggleLyricsStage(false);

  // 下载管理视图筛选、刷新、清理与抽屉跳转按钮
  document.querySelectorAll('[data-dl-filter]').forEach((btn) => {
    btn.onclick = () => {
      state.downloadFilter = btn.dataset.dlFilter;
      document.querySelectorAll('[data-dl-filter]').forEach((b) => b.classList.toggle('active', b === btn));
      renderDownloadsPage();
    };
  });
  $('#refreshDownloadsBtn').onclick = () => refreshDownloadQueues(false);
  $('#clearDoneDownloadsBtn').onclick = () => clearDownloadQueue('completed');
  $('#clearAllDownloadsBtn').onclick = () => clearDownloadQueue('all');
  $('#openDlManageBtn').onclick = () => {
    $('#dlDrawer').hidden = true;
    switchView('downloads');
  };
  $('#drawerClearDoneBtn').onclick = () => clearDownloadQueue('completed');
  $('#stageAddPlaylistBtn').onclick = () => {
    if (state.currentTrack?.kind === 'library') openAddToPlaylistDialog(state.currentTrack.raw);
  };
  $('#stageEditInfoBtn').onclick = () => {
    if (state.currentTrack?.kind === 'library') openTrackInfoDialog(state.currentTrack.raw);
  };
  $('#stageDownloadBtn').onclick = () => {
    if (state.currentTrack?.kind === 'online') {
      startOnlineDownload(state.currentTrack.token, `${state.currentTrack.title} - ${state.currentTrack.artist}`);
    } else if (state.currentTrack?.kind === 'chart') {
      startChartDownload(state.currentTrack.chart_id, state.currentTrack.item_id, `${state.currentTrack.title} - ${state.currentTrack.artist}`);
    }
  };
  $('#stageFetchLyricBtn').onclick = () => {
    if (state.currentTrack?.kind === 'library') fetchLyricForLocalTrack(state.currentTrack.raw);
  };
  $('#stageEditLyricBtn').onclick = () => {
    if (state.currentTrack?.kind === 'library') openLyricEditor(state.currentTrack.raw);
  };
  $('#lyricEarlier2Btn').onclick = () => adjustLyricOffset(2);
  $('#lyricEarlierHalfBtn').onclick = () => adjustLyricOffset(0.5);
  $('#lyricLaterHalfBtn').onclick = () => adjustLyricOffset(-0.5);
  $('#lyricLater2Btn').onclick = () => adjustLyricOffset(-2);
  $('#lyricOffsetResetBtn').onclick = () => adjustLyricOffset(null);
  $('#lyricOffsetSaveBtn').onclick = () => saveLyricOffsetToServer();

  // 底部播放控制与抽屉（点击播放模式向上弹出列表直选）
  $('#modeBtn').onclick = (e) => {
    e.stopPropagation();
    closeTrackContextMenu();
    togglePlayModeMenu();
  };
  document.querySelectorAll('#playModeMenu .mode-option').forEach((opt) => {
    opt.onclick = (e) => {
      e.stopPropagation();
      selectPlayMode(opt.dataset.playMode);
    };
  });
  $('#playBtn').onclick = () => {
    if (!state.currentTrack) {
      if (state.queue.length) loadAndPlayTrack(state.queue[0]);
      else showToast('请先选择一首歌曲');
      return;
    }
    if (audio.paused) audio.play().catch(() => {});
    else audio.pause();
  };
  $('#prevBtn').onclick = () => stepTrack(-1);
  $('#nextBtn').onclick = () => stepTrack(1);
  $('#muteBtn').onclick = () => {
    if (state.muted) setVolume(state.volume > 0 ? state.volume : 0.8);
    else { state.muted = true; audio.volume = 0; $('#volFill').style.width = '0%'; $('#muteBtn').textContent = '🔇'; }
  };

  $('#queueToggleBtn').onclick = () => { $('#dlDrawer').hidden = true; $('#queueDrawer').hidden = !$('#queueDrawer').hidden; };
  $('#closeQueueBtn').onclick = () => { $('#queueDrawer').hidden = true; };
  $('#clearQueueBtn').onclick = () => { state.queue = []; state.queueIndex = -1; renderQueueDrawer(); };
  $('#dlToggleBtn').onclick = () => {
    $('#queueDrawer').hidden = true;
    $('#dlDrawer').hidden = !$('#dlDrawer').hidden;
    if (!$('#dlDrawer').hidden) refreshDownloadQueues(true);
  };
  $('#closeDlBtn').onclick = () => { $('#dlDrawer').hidden = true; };

  // 进度条与音量滑块
  bindSlider($('#seekTrack'), (ratio) => {
    if (Number.isFinite(audio.duration) && audio.duration > 0) {
      audio.currentTime = ratio * audio.duration;
    }
  });
  bindSlider($('#volTrack'), (ratio) => setVolume(ratio));

  // Audio 元素事件
  audio.addEventListener('play', () => {
    $('#playBtn').textContent = '⏸';
    syncMediaSessionPlaybackState('playing');
  });
  audio.addEventListener('pause', () => {
    $('#playBtn').textContent = '▶';
    syncMediaSessionPlaybackState(state.currentTrack ? 'paused' : 'none');
  });
  audio.addEventListener('loadedmetadata', () => {
    $('#durTime').textContent = fmtTime(audio.duration);
    if (state.pendingSeekSec !== null && Number.isFinite(audio.duration)) {
      audio.currentTime = Math.min(state.pendingSeekSec, Math.max(0, audio.duration - 1));
      state.pendingSeekSec = null;
    }
    syncMediaSessionPlaybackState();
  });
  audio.addEventListener('seeked', () => syncMediaSessionPlaybackState());
  audio.addEventListener('timeupdate', () => {
    const dur = audio.duration || 0;
    const cur = audio.currentTime || 0;
    $('#curTime').textContent = fmtTime(cur);
    const pct = dur ? Math.min(100, (cur / dur) * 100) : 0;
    $('#seekFill').style.width = `${pct}%`;
    $('#seekThumb').style.left = `${pct}%`;
    syncActiveLyric(cur);
  });
  audio.addEventListener('ended', () => stepTrack(1, true));
  audio.addEventListener('error', () => {
    if (state.currentTrack) showToast(`播放失败：${state.currentTrack.title}（可切换其他音乐源重试）`);
  });

  // 全局接管页面右键菜单（保留输入框原生复制粘贴，其余空白处阻止浏览器原生菜单并收起当前自定义菜单）
  document.addEventListener('contextmenu', (e) => {
    if (e.target && e.target.closest && e.target.closest('input, textarea, [contenteditable="true"]')) {
      return;
    }
    e.preventDefault();
    closeTrackContextMenu();
    closePlayModeMenu();
  });

  // 底部正在播放栏与纯歌词页歌曲信息卡右键也可直接操作当前播放曲目
  const bindCurrentTrackContextMenu = (el) => {
    if (!el) return;
    el.addEventListener('contextmenu', (e) => {
      if (!state.currentTrack) return;
      const ctx = buildContextTargetFromPlayable(state.currentTrack, {
        inQueue: true,
        rowEl: null,
        onPlay: () => {
          if (audio.paused) audio.play().catch(() => {});
          else audio.pause();
        },
      });
      if (ctx) openTrackContextMenu(e, ctx);
    });
  };
  bindCurrentTrackContextMenu($('#toggleStageBtn'));
  bindCurrentTrackContextMenu($('.stage-info'));
  bindCurrentTrackContextMenu($('#bottomLyricBar'));

  // 全局右键菜单与播放模式弹层自动收起（外部点击 / 滚动 / 缩放 / Esc）
  document.addEventListener('click', (e) => {
    const menu = $('#trackContextMenu');
    if (menu && !menu.hidden && !menu.contains(e.target)) closeTrackContextMenu();
    const picker = $('#playModePicker');
    const modeMenu = $('#playModeMenu');
    if (modeMenu && !modeMenu.hidden && picker && !picker.contains(e.target)) closePlayModeMenu();
  });
  $('#contentScroll').addEventListener('scroll', () => { closeTrackContextMenu(); closePlayModeMenu(); }, { passive: true });
  window.addEventListener('resize', () => { closeTrackContextMenu(); closePlayModeMenu(); });

  // 全局快捷键接管：物理多媒体键兜底、上下音量、左右快进/快退 20 秒、Alt+左右切歌、空格播停、Delete 删除选中项
  document.addEventListener('keydown', (e) => {
    // 物理独立多媒体键在前台兜底响应（带 300ms 防抖避免与系统 MediaSession 重复触发）
    if (e.key === 'MediaPlayPause' || e.code === 'MediaPlayPause') {
      e.preventDefault();
      if (!shouldSkipDuplicateMediaAction('playpause')) $('#playBtn').click();
      return;
    }
    if (e.key === 'MediaPlay') {
      e.preventDefault();
      if (!shouldSkipDuplicateMediaAction('playpause')) {
        if (state.currentTrack) audio.play().catch(() => {});
        else if (state.queue.length) loadAndPlayTrack(state.queue[0]);
      }
      return;
    }
    if (e.key === 'MediaPause') {
      e.preventDefault();
      if (!shouldSkipDuplicateMediaAction('playpause')) audio.pause();
      return;
    }
    if (e.key === 'MediaStop' || e.code === 'MediaStop') {
      e.preventDefault();
      if (!shouldSkipDuplicateMediaAction('stop')) stopPlayback();
      return;
    }
    if (e.key === 'MediaTrackPrevious' || e.code === 'MediaTrackPrevious') {
      e.preventDefault();
      if (!shouldSkipDuplicateMediaAction('prev')) stepTrack(-1);
      return;
    }
    if (e.key === 'MediaTrackNext' || e.code === 'MediaTrackNext') {
      e.preventDefault();
      if (!shouldSkipDuplicateMediaAction('next')) stepTrack(1);
      return;
    }

    // 任意自定义 dialog 打开期间交由弹窗自身按键逻辑处理（如删除确认框回车确认）
    if (document.querySelector('dialog[open]')) return;

    if (e.key === 'Escape') {
      const menu = $('#trackContextMenu');
      if (menu && !menu.hidden) { closeTrackContextMenu(); return; }
      const modeMenu = $('#playModeMenu');
      if (modeMenu && !modeMenu.hidden) { closePlayModeMenu(); return; }
      if (!$('#lyricsStage').hidden) toggleLyricsStage(false);
      return;
    }
    if (e.target && e.target.closest && e.target.closest('input, textarea, [contenteditable="true"]')) return;

    const noMod = !e.ctrlKey && !e.metaKey && !e.altKey;
    if (e.code === 'Space' && noMod) {
      e.preventDefault();
      $('#playBtn').click();
      return;
    }
    if (e.code === 'ArrowUp' && noMod) {
      e.preventDefault();
      adjustVolumeByStep(0.05);
      return;
    }
    if (e.code === 'ArrowDown' && noMod) {
      e.preventDefault();
      adjustVolumeByStep(-0.05);
      return;
    }
    if (e.code === 'ArrowRight') {
      if (e.altKey) { e.preventDefault(); stepTrack(1); }
      else if (noMod) { e.preventDefault(); seekAudioBySeconds(20); }
      return;
    }
    if (e.code === 'ArrowLeft') {
      if (e.altKey) { e.preventDefault(); stepTrack(-1); }
      else if (noMod) { e.preventDefault(); seekAudioBySeconds(-20); }
      return;
    }
    if (e.key === 'Delete' && noMod) {
      e.preventDefault();
      triggerDeleteForSelected();
    }
  });
  window.addEventListener('beforeunload', () => {
    state.localTracks.forEach((t) => URL.revokeObjectURL(t.audioUrl));
  });
}

/**
 * 页面入口初始化：恢复本地偏好并加载音源、曲库与歌单。
 */
async function bootstrap() {
  renderPlayMode();
  setVolume(Number.isFinite(state.volume) ? state.volume : 0.8);
  initEvents();
  await Promise.all([loadSourcesMeta(), loadCharts(), refreshLibrary(''), loadPlaylists()]);
  refreshDownloadQueues(false);
  renderQueueDrawer();
  renderCurrentViewList();
}

bootstrap();
