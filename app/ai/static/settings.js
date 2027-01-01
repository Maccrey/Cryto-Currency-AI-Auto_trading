'use strict';
const $ = (id) => document.getElementById(id);
const form = $('profile');
const fields = form.elements;
const modes = document.querySelectorAll('[data-mode]');
const won = (value) => (Number.isFinite(value) ? Math.floor(value).toLocaleString('ko-KR') + '원' : '—');
let saved,
  mode = 'demo',
  venue,
  dirty = false,
  busy = false;
const pairQuery = (market) => '?market=' + encodeURIComponent(market);
const pairName = (market) => market.slice(4) + ' / KRW';
let editingPairs = false;

function message(text = '', error = false) {
  $('message').textContent = text;
  $('message').classList.toggle('error', error);
}

function credentialState(exchange) {
  venue = exchange;
  const registered = saved.live.credentials[venue];
  fields.exchange.value = venue;
  fields.fee_pct.value = saved.live.fees[venue];
  $('venue').textContent = venue === 'upbit' ? '업비트' : '코인원';
  $('keyLabel').textContent = venue === 'upbit' ? 'Access Key' : 'Access Token';
  $('registered').textContent = registered ? '키 등록됨' : '키 미등록';
  $('registered').classList.toggle('ready', registered);
  for (const field of [fields.access, fields.secret]) {
    field.value = '';
    field.placeholder = registered ? '저장된 키 유지' : '새 키 입력';
  }
}

function preview() {
  if (mode === 'live') {
    $('loss').textContent = won(fields.daily_loss.valueAsNumber);
    $('keyStatus').textContent =
      fields.access.value || fields.secret.value
        ? '입력 중'
        : saved.live.credentials[venue]
          ? '등록됨 · 미검증'
          : '미등록';
    return;
  }
  const available = Math.max(0, fields.initial.valueAsNumber - fields.reserve.valueAsNumber);
  const weight = fields.weight_pct.valueAsNumber;
  $('available').textContent = won(available);
  $('ceiling').textContent = won((available * weight) / 100);
  $('weight').textContent = Number.isFinite(weight) ? weight + '%' : '—';
  $('autoNote').textContent = !saved.demo.server_enabled
    ? '서버의 AUTO_TRADING_ENABLED 설정이 꺼져 있어 관찰 모드로만 실행합니다.'
    : fields.enabled.checked
      ? 'AI가 5분마다 판단합니다. 매수 기준에 최근 검증 오차를 더하고 예상 순수익률이 2%를 넘으면 비중을 줄입니다. 조건을 변경하면 다시 학습합니다.'
      : '자동매매를 끄면 학습과 예측은 계속하고 보유분은 손절 또는 시간 만료 시 청산합니다.';
}

function render() {
  const demo = mode === 'demo';
  $('marketsPanel').hidden = !demo;
  document.querySelector('.pair').textContent = demo ? pairName(saved.market) : '전체 공통';
  const profile = saved[mode];
  for (const button of modes) button.setAttribute('aria-pressed', String(button.dataset.mode === mode));
  for (const [id, visible] of [
    ['demoAccount', demo],
    ['liveAccount', !demo],
    ['demoReview', demo],
    ['liveReview', !demo],
  ]) {
    $(id).hidden = !visible;
    for (const input of $(id).querySelectorAll('input')) input.disabled = !visible;
  }
  for (const input of form.querySelectorAll('input[type=number]')) {
    input.value = profile[input.name] ?? '';
    input.readOnly = false;
    if (input.step === '1' && !input.max) input.max = '1000000000000';
  }
  fields.access.value = fields.secret.value = '';
  $('runtime').textContent = saved.demo.enabled ? '데모 자동매매' : '데모 관찰 중';
  $('reviewTitle').textContent = demo ? '데모 주문 미리보기' : '실거래 설정 요약';
  $('save').textContent = demo ? '데모 설정 저장' : '실거래 설정 저장';
  if (demo) {
    fields.initial.readOnly = profile.capital_locked;
    fields.fee_pct.readOnly = fields.stop_pct.readOnly = profile.position_open;
    fields.enabled.checked = profile.enabled;
    fields.enabled.disabled = !profile.server_enabled;
    $('equity').textContent = won(profile.equity);
    $('capitalNote').textContent = profile.position_open
      ? '보유 중에는 시작 자금, 손절 기준과 수수료를 변경할 수 없습니다.'
      : profile.capital_locked
        ? '체결 기록이 있어 시작 자금이 고정되어 있습니다.'
        : '시작 자금은 첫 체결 전까지 변경할 수 있습니다. 손절 기준의 최댓값은 1%입니다.';
  } else {
    credentialState(profile.exchange);
  }
  message();
  dirty = false;
  $('revert').disabled = true;
  preview();
}

function discard() {
  return !(dirty || editingPairs) || window.confirm('저장하지 않은 변경 내용을 버릴까요?');
}
for (const button of modes)
  button.onclick = () => {
    if (!saved || busy || mode === button.dataset.mode || !discard()) return;
    editPairs(false);
    mode = button.dataset.mode;
    render();
  };
$('revert').onclick = () => render();
form.oninput = (event) => {
  if (event.target.name === 'exchange') {
    const editing =
      fields.access.value || fields.secret.value || fields.fee_pct.valueAsNumber !== saved.live.fees[venue];
    if (editing && !window.confirm('거래소를 변경하면 입력 중인 API 키와 수수료가 지워집니다. 변경할까요?')) {
      fields.exchange.value = venue;
      return;
    }
    credentialState(event.target.value);
  }
  dirty = true;
  $('revert').disabled = false;
  message();
  preview();
};
window.addEventListener('beforeunload', (event) => {
  if (dirty || editingPairs) {
    event.preventDefault();
    event.returnValue = true;
  }
});

async function request(path, options = {}) {
  const response = await fetch(path, { cache: 'no-store', signal: AbortSignal.timeout(12000), ...options });
  const result = await response.json().catch(() => null);
  if (!response.ok || !result) {
    const error = new Error(result?.detail || '서버에서 설정을 처리하지 못했습니다.');
    error.status = response.status;
    throw error;
  }
  return result;
}

form.onsubmit = async (event) => {
  event.preventDefault();
  if (busy || !saved) return;
  if (editingPairs) return message('먼저 거래쌍 선택을 적용하거나 취소하세요.', true);
  const values = {};
  for (const input of form.querySelectorAll('input[type=number]:enabled'))
    values[input.name] = input.valueAsNumber;
  if (mode === 'demo') {
    values.enabled = fields.enabled.checked;
    if (values.initial - values.reserve < values.min_order)
      return message('시작 자금에서 예비금을 뺀 금액이 최소 주문 금액보다 작습니다.', true);
    if (values.daily_loss > values.initial) return message('일일 손실 한도가 시작 자금을 넘습니다.', true);
  } else {
    values.exchange = venue;
    values.access = fields.access.value.trim();
    values.secret = fields.secret.value.trim();
    if (Boolean(values.access) !== Boolean(values.secret))
      return message('API 키 두 개를 함께 입력하세요.', true);
    if (
      values.access &&
      saved.live.credentials[venue] &&
      !window.confirm($('venue').textContent + '에 등록된 API 키를 교체할까요?')
    )
      return;
  }
  busy = $('inputs').disabled = $('save').disabled = $('revert').disabled = true;
  message('저장 중…');
  try {
    const updated = await request('/settings/' + mode + (mode === 'demo' ? pairQuery(saved.market) : ''), {
      method: 'PUT',
      headers: {
        'Content-Type': 'application/json',
        'X-Orbit-Settings': '1',
        'If-Match': saved[mode].revision,
      },
      body: JSON.stringify(values),
    });
    if (!saved) return;
    if (mode === 'demo') await loadProfile(saved.market);
    else {
      saved[mode] = updated;
      render();
    }
    message(
      mode === 'demo'
        ? '데모 계좌에 설정을 적용했습니다.'
        : '실거래 설정을 저장했습니다. 현재 AI 데모는 그대로 유지됩니다.',
    );
  } catch (error) {
    if (error.status === 401) return showLogin(expired);
    message(
      error instanceof TypeError || error.name === 'TimeoutError'
        ? '연결이 지연됩니다. 새로고침 후 저장 여부를 확인하세요.'
        : error.message,
      true,
    );
  } finally {
    busy = $('inputs').disabled = $('save').disabled = false;
    $('revert').disabled = !dirty;
  }
};

const expired = '로그인이 만료되었습니다. 다시 로그인하세요.';
const sessionEvents = 'BroadcastChannel' in window ? new BroadcastChannel('orbit-settings') : null;
let timer;
function notice(id, text = '', error = false) {
  $(id).textContent = text;
  $(id).classList.toggle('error', error);
}
function showLogin(text = '', error = false) {
  clearTimeout(timer);
  saved = null;
  dirty = false;
  editingPairs = false;
  $('marketsPanel').hidden = true;
  $('modelFile').value = '';
  notice('pairMessage');
  mode = 'demo';
  $('security').close();
  $('changePassword').reset();
  form.reset();
  $('login').reset();
  $('runtime').textContent = 'AI 데모';
  $('loading').hidden = $('session').hidden = $('title').hidden = form.hidden = true;
  $('login').hidden = false;
  notice('loginMessage', text, error);
  $('password').focus({ preventScroll: true });
}
function finish(text) {
  showLogin(text);
  sessionEvents?.postMessage('signed-out');
}
if (sessionEvents) sessionEvents.onmessage = () => showLogin('다른 탭에서 로그아웃했습니다.');

function editPairs(active) {
  editingPairs = active;
  $('managePairs').setAttribute('aria-expanded', String(active));
  $('pairOptions').hidden = !active;
  $('pairChoices').replaceChildren(
    ...saved.pairs.available.map((market) => {
      const label = document.createElement('label');
      const check = document.createElement('input');
      check.type = 'checkbox';
      check.value = market;
      check.checked = saved.pairs.markets.includes(market);
      label.append(check, pairName(market));
      return label;
    }),
  );
  notice('pairMessage');
}
function modelInfo(info) {
  const date = (t) => new Date(t * 1000).toLocaleString('ko-KR', { timeZone: 'Asia/Seoul', hour12: false });
  $('modelZip').disabled = $('modelJson').disabled = !info.available;
  $('loadModel').disabled = saved.demo.position_open;
  const source = info.imported ? '파일에서 불러옴' : '자체 학습';
  let text = info.available
    ? source + ' · ' + date(info.created) + ' KST'
    : info.seeding
      ? '초기 학습용 1분봉 수집 중'
      : info.training
        ? '학습 및 검증 중'
        : '학습 대기 중';
  if (info.ready_at) text += ' · ' + date(info.ready_at) + ' KST 학습·검증 결과 반영 예정';
  if (info.stale) text += ' · 모델 기한 경과로 새 진입 중지';
  if (saved.demo.position_open) text += ' · 보유 중 교체 불가';
  $('modelInfo').textContent = text;
}
function showMarket() {
  $('activePair').replaceChildren(
    ...saved.pairs.markets.map((market) => new Option(pairName(market), market)),
  );
  $('activePair').value = saved.market;
  history.replaceState(null, '', '/settings' + pairQuery(saved.market));
  document.querySelector('.caption').textContent = pairName(saved.market);
  for (const a of document.querySelectorAll('.back, .brand')) a.href = '/dashboard' + pairQuery(saved.market);
  editPairs(false);
  modelInfo(saved.model);
}
async function loadProfile(market = new URLSearchParams(location.search).get('market')) {
  try {
    saved = await request('/settings/current' + (market ? pairQuery(market) : ''));
    showMarket();
    render();
    $('sessionNote').classList.toggle('initial', saved.session.initial);
    $('sessionNote').textContent = saved.session.initial
      ? '초기 비밀번호를 사용 중입니다. 새 비밀번호로 변경하세요.'
      : '로그인 후 30분이 지나면 자동 로그아웃됩니다.';
    $('login').hidden = $('loading').hidden = true;
    $('session').hidden = $('title').hidden = form.hidden = false;
    clearTimeout(timer);
    timer = setTimeout(() => showLogin(expired), saved.session.expires_in * 1000);
  } catch (error) {
    if (error.status === 409 && market) return loadProfile(null);
    if (error.status === 401) return showLogin();
    showLogin(error.status ? error.message : '서버 연결을 확인하고 다시 시도하세요.', true);
  }
}

async function pairAction(action) {
  if (!saved || busy) return;
  busy = $('marketsPanel').disabled = $('inputs').disabled = $('save').disabled = true;
  notice('pairMessage', '처리 중…');
  try {
    await action();
  } catch (error) {
    if (error.status === 401) return showLogin(expired);
    notice(
      'pairMessage',
      error.status ? error.message : '처리 결과를 확인하지 못했습니다. 새로고침하세요.',
      true,
    );
  } finally {
    busy = $('marketsPanel').disabled = $('inputs').disabled = $('save').disabled = false;
  }
}
$('activePair').onchange = () => {
  if (busy || !discard()) {
    $('activePair').value = saved.market;
    return;
  }
  pairAction(() => loadProfile($('activePair').value));
};
$('managePairs').onclick = () => {
  if (busy) return;
  if (dirty) return notice('pairMessage', '데모 설정을 먼저 저장하거나 되돌리세요.', true);
  editPairs(!editingPairs);
};
$('cancelPairs').onclick = () => editPairs(false);
$('savePairs').onclick = () => {
  const markets = Array.from($('pairChoices').querySelectorAll(':checked'), (input) => input.value);
  if (!markets.length) return notice('pairMessage', '거래쌍을 하나 이상 선택하세요.', true);
  if (dirty) return notice('pairMessage', '데모 설정을 먼저 되돌리세요.', true);
  pairAction(async () => {
    const result = await request('/settings/markets', {
      method: 'PUT',
      headers: {
        'Content-Type': 'application/json',
        'X-Orbit-Settings': '1',
        'If-Match': saved.pairs.revision,
      },
      body: JSON.stringify({ markets }),
    });
    if (!saved) return;
    await loadProfile(result.markets.includes(saved.market) ? saved.market : result.markets[0]);
    notice('pairMessage', '선택한 거래쌍을 대시보드에 적용했습니다.');
  });
};
function downloadModel(format) {
  pairAction(async () => {
    const market = saved.market;
    const response = await fetch('/settings/model' + pairQuery(market) + '&format=' + format, {
      cache: 'no-store',
      signal: AbortSignal.timeout(12000),
    });
    if (!response.ok) {
      const error = new Error((await response.json()).detail);
      error.status = response.status;
      throw error;
    }
    const url = URL.createObjectURL(await response.blob());
    const link = document.createElement('a');
    link.href = url;
    link.download =
      response.headers.get('content-disposition')?.match(/filename="([^"]+)"/)?.[1] ||
      'orbit-' + market + '.' + format;
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 30000);
    notice('pairMessage', pairName(market) + ' 모델 다운로드를 시작했습니다.');
  });
}
$('modelZip').onclick = () => downloadModel('zip');
$('modelJson').onclick = () => downloadModel('json');
$('loadModel').onclick = () => {
  if (busy) return;
  if (dirty || editingPairs) return notice('pairMessage', '먼저 설정을 적용하거나 취소하세요.', true);
  $('modelFile').click();
};
$('modelFile').onchange = () => {
  const file = $('modelFile').files[0];
  $('modelFile').value = '';
  if (!file || !saved || busy) return;
  if (!/\.(zip|json)$/i.test(file.name) || !file.size || file.size > 128 * 1024)
    return notice('pairMessage', '128KB 이하의 ZIP 또는 JSON 파일을 선택하세요.', true);
  const market = saved.market;
  if (
    !confirm(
      pairName(market) +
        '의 현재 모델을 ' +
        file.name +
        ' 파일로 교체할까요?\n다음 정기 학습 모델이 적용될 때까지 데모 판단에 사용합니다. 학습 기준이 2시간을 넘은 모델은 신규 진입을 중지합니다.',
    )
  )
    return;
  pairAction(async () => {
    const bytes = new Uint8Array(await file.arrayBuffer());
    let binary = '';
    for (const byte of bytes) binary += String.fromCharCode(byte);
    const result = await request('/settings/model' + pairQuery(market), {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json', 'X-Orbit-Settings': '1' },
      body: JSON.stringify({ data: btoa(binary) }),
    });
    if (!saved) return;
    saved.model = result;
    modelInfo(result);
    notice(
      'pairMessage',
      pairName(market) +
        ' 모델을 적용했습니다. ' +
        (result.stale
          ? '학습 기준 시각이 2시간을 지나 다음 학습까지 신규 진입을 보류합니다.'
          : '다음 5분봉부터 판단에 사용합니다.'),
    );
  });
};
setInterval(async () => {
  if (!saved || busy || mode !== 'demo' || document.hidden) return;
  const profile = saved;
  try {
    const latest = await request('/settings/current' + pairQuery(profile.market));
    if (saved !== profile || busy) return;
    saved.model = latest.model;
    saved.demo.position_open = latest.demo.position_open;
    modelInfo(saved.model);
  } catch (error) {
    if (error.status === 401) showLogin(expired);
    if (error.status === 409) notice('pairMessage', '거래쌍 목록이 변경되었습니다. 새로고침하세요.', true);
  }
}, 30000);
function sendAuth(action, body) {
  return request('/settings/' + action, {
    method: action === 'password' ? 'PUT' : 'POST',
    headers: { 'Content-Type': 'application/json', 'X-Orbit-Settings': '1' },
    body: JSON.stringify(body),
  });
}
$('login').onsubmit = async (event) => {
  event.preventDefault();
  const button = $('login').querySelector('button');
  if (button.disabled) return;
  button.disabled = true;
  notice('loginMessage', '확인 중…');
  try {
    await sendAuth('login', { password: $('password').value });
    await loadProfile();
  } catch (error) {
    showLogin(error.status ? error.message : '로그인하지 못했습니다. 연결을 확인하세요.', true);
  } finally {
    $('login').reset();
    button.disabled = false;
  }
};
$('logout').onclick = async () => {
  if (busy || !discard()) return;
  try {
    await sendAuth('logout', {});
    finish('로그아웃했습니다.');
  } catch {
    showLogin('서버에서 로그아웃을 확인하지 못했습니다. 연결을 확인하고 다시 시도하세요.', true);
  }
};
$('openPassword').onclick = () => {
  if (busy || !discard()) return;
  notice('passwordMessage');
  $('security').showModal();
  $('oldPassword').focus();
};
$('cancelPassword').onclick = () => $('security').close();
$('security').onclose = () => $('changePassword').reset();
$('changePassword').onsubmit = async (event) => {
  event.preventDefault();
  const button = $('changePassword').querySelector('button[type=submit]');
  if (button.disabled) return;
  const newPassword = $('newPassword').value;
  if (newPassword !== $('confirmPassword').value)
    return notice('passwordMessage', '새 비밀번호가 서로 다릅니다.', true);
  if (newPassword === $('oldPassword').value)
    return notice('passwordMessage', '현재 비밀번호와 다른 값을 입력하세요.', true);
  button.disabled = $('cancelPassword').disabled = true;
  notice('passwordMessage', '변경 중…');
  try {
    await sendAuth('password', {
      password: $('oldPassword').value,
      new_password: newPassword,
      confirmation: $('confirmPassword').value,
    });
    finish('비밀번호를 변경했습니다. 새 비밀번호로 로그인하세요.');
  } catch (error) {
    if (error.status === 401) return showLogin(expired);
    $('oldPassword').value = '';
    notice('passwordMessage', error.status ? error.message : '서버 연결을 확인하세요.', true);
  } finally {
    button.disabled = $('cancelPassword').disabled = false;
  }
};
window.addEventListener('pagehide', () => {
  $('login').reset();
  $('changePassword').reset();
  form.reset();
  form.hidden = true;
});
window.addEventListener('pageshow', (e) => {
  if (e.persisted) location.reload();
});
loadProfile();
