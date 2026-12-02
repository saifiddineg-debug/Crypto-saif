const $ = (selector) => document.querySelector(selector);
const state = { data: null, sound: false, lastSignalIds: new Set(), audio: null };
const timeframeKeys = ['15m', '1h', '4h'];
const esc = (value) => String(value ?? '').replace(/[&<>"']/g, (char) => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[char]));
function formatPrice(value) {
  const number = Number(value);
  if (!Number.isFinite(number) || number <= 0) return '—';
  return new Intl.NumberFormat('en-US', {maximumSignificantDigits: 7}).format(number);
}
function compact(value) {
  const number = Number(value || 0);
  if (number >= 1e9) return '$' + (number / 1e9).toFixed(2) + 'B';
  if (number >= 1e6) return '$' + (number / 1e6).toFixed(2) + 'M';
  if (number >= 1e3) return '$' + (number / 1e3).toFixed(1) + 'K';
  return '$' + number.toFixed(0);
}
function toast(message) {
  const node = $('#toast'); node.textContent = message; node.classList.add('show');
  clearTimeout(toast.timer); toast.timer = setTimeout(() => node.classList.remove('show'), 2600);
}
function playTone() {
  if (!state.sound) return;
  try {
    state.audio ||= new (window.AudioContext || window.webkitAudioContext)();
    if (state.audio.state === 'suspended') state.audio.resume();
    const oscillator = state.audio.createOscillator(); const gain = state.audio.createGain();
    oscillator.type = 'sine'; oscillator.frequency.value = 880;
    gain.gain.setValueAtTime(.0001, state.audio.currentTime);
    gain.gain.exponentialRampToValueAtTime(.12, state.audio.currentTime + .03);
    gain.gain.exponentialRampToValueAtTime(.0001, state.audio.currentTime + .35);
    oscillator.connect(gain); gain.connect(state.audio.destination);
    oscillator.start(); oscillator.stop(state.audio.currentTime + .36);
  } catch (_) { /* الصوت يعتمد على دعم المتصفح وتفاعل المستخدم. */ }
}
function renderMarket(assets) {
  const query = $('#search').value.trim().toLowerCase();
  const filtered = assets.filter(a => `${a.symbol} ${a.pair}`.toLowerCase().includes(query));
  $('#shown-count').textContent = `${filtered.length} أصل`;
  if (!filtered.length) {
    $('#market-body').innerHTML = `<tr><td colspan="7" class="empty">${assets.length ? 'لا توجد نتائج مطابقة' : 'بانتظار اكتمال أول فحص للسوق...'}</td></tr>`; return;
  }
  $('#market-body').innerHTML = filtered.map(asset => {
    const chips = timeframeKeys.map(key => {
      const item = asset.timeframes?.[key];
      if (!item || item.status === 'NO_DATA') return '<span class="signal-chip wait">—</span>';
      if (item.status === 'BUY') return `<span class="signal-chip buy">↗ شراء · ${Number(item.score)}%</span>`;
      return `<span class="signal-chip wait">انتظار${Number.isFinite(Number(item.score)) ? ` · ${Number(item.score)}%` : ''}</span>`;
    });
    return `<tr><td><div class="asset"><span class="coin-icon">${esc(String(asset.symbol).slice(0,1).toUpperCase())}</span><span><b>${esc(asset.symbol)}</b><small>${esc(asset.pair)}</small></span></div></td><td class="price">${formatPrice(asset.price)}</td><td>${compact(asset.volume24h)}</td><td>${chips[0]}</td><td>${chips[1]}</td><td>${chips[2]}</td><td>${compact(asset.liquidity)}</td></tr>`;
  }).join('');
}
function renderSignals(assets) {
  const signals = [];
  assets.forEach(asset => timeframeKeys.forEach(key => {
    const item = asset.timeframes?.[key];
    if (item?.status === 'BUY') signals.push({asset, key, item});
  }));
  signals.sort((a,b) => b.item.score - a.item.score);
  $('#signals-list').innerHTML = signals.length ? signals.slice(0, 12).map(({asset,key,item}) =>
    `<div class="signal-row"><div class="row-main"><b>↗ ${esc(asset.symbol)} <span class="signal-chip buy">شراء</span></b><small>${esc(item.label)} · درجة ترشيح ${item.score}% · فوليوم ×${Number(item.volume_ratio || 0).toFixed(1)}</small></div><div class="row-data">دخول ${formatPrice(item.entry)}<br><small>هدف ${formatPrice(item.target)}</small></div></div>`
  ).join('') : '<div class="empty">لا توجد إشارات شراء مطابقة للحد حاليًا</div>';
}
function renderTrades(trades) {
  if (!trades?.length) { $('#trades-list').innerHTML = '<div class="empty">سيظهر السجل هنا بعد ظهور الإشارات</div>'; return; }
  const status = {OPEN:'مفتوحة',WIN:'ربح افتراضي',LOSS:'خسارة افتراضية',EXPIRED:'منتهية'};
  $('#trades-list').innerHTML = trades.slice(0, 20).map(trade => {
    const date = new Date(Number(trade.created_at) * 1000).toLocaleString('ar', {month:'short',day:'numeric',hour:'2-digit',minute:'2-digit'});
    return `<div class="trade-row"><div class="row-main"><b>${esc(trade.symbol)} · ${esc(trade.timeframe)}</b><small>${date} · دخول ${formatPrice(trade.entry)}</small></div><div class="row-data"><span class="status-text status-${esc(trade.status)}">${status[trade.status] || esc(trade.status)}</span><br><small>هدف ${formatPrice(trade.target)}</small></div></div>`;
  }).join('');
}
function maybeNotify(data) {
  const trades = data.trades || [];
  const current = new Set(trades.filter(t => t.status === 'OPEN').map(t => String(t.id)));
  if (state.lastSignalIds.size) {
    const fresh = trades.filter(t => t.status === 'OPEN' && !state.lastSignalIds.has(String(t.id)));
    if (fresh.length) { playTone(); toast(`إشارة شراء جديدة: ${fresh[0].symbol} · ${fresh[0].timeframe}`); }
  }
  state.lastSignalIds = current;
}
function render(data) {
  state.data = data;
  $('#asset-count').textContent = data.assets.length;
  $('#wins').textContent = data.stats.wins; $('#losses').textContent = data.stats.losses;
  $('#win-rate').textContent = `${data.stats.win_rate}%`;
  $('#scan-status').textContent = data.scanning ? 'يتم فحص السوق' : data.updated_at ? 'متصل · آخر فحص مكتمل' : 'بانتظار البيانات';
  $('#status-dot').className = `dot ${data.error ? 'bad' : data.updated_at ? 'good' : ''}`;
  $('#last-updated').textContent = data.updated_at ? `آخر فحص ${new Date(data.updated_at).toLocaleTimeString('ar', {hour:'2-digit',minute:'2-digit',second:'2-digit'})}` : 'بانتظار البيانات';
  const error = $('#error-banner');
  if (data.error) { error.textContent = `تعذر جلب البيانات: ${data.error} · سيحاول التطبيق مجددًا تلقائيًا.`; error.classList.remove('hidden'); }
  else error.classList.add('hidden');
  renderMarket(data.assets); renderSignals(data.assets); renderTrades(data.trades); maybeNotify(data);
  if ($('#threshold').value !== String(data.threshold)) $('#threshold').value = String(data.threshold);
  $('#modal-threshold').value = String(data.threshold);
}
async function refresh() {
  try { const response = await fetch('/api/dashboard', {cache:'no-store'}); if (!response.ok) throw new Error('تعذر الاتصال بالخادم'); render(await response.json()); }
  catch (error) { $('#scan-status').textContent = 'تعذر الاتصال'; $('#status-dot').className = 'dot bad'; }
}
async function saveThreshold(value) {
  const response = await fetch('/api/settings', {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({threshold:Number(value)})});
  const data = await response.json(); if (!response.ok) throw new Error(data.error || 'تعذر حفظ الإعداد');
  $('#threshold').value = value; $('#modal-threshold').value = value; toast(`تم ضبط حد الإشارة على ${value}%`);
}
$('#threshold').addEventListener('change', async e => { try { await saveThreshold(e.target.value); } catch (err) { toast(err.message); } });
$('#search').addEventListener('input', () => state.data && renderMarket(state.data.assets));
$('#sound-toggle').addEventListener('click', async () => {
  state.sound = !state.sound; const button = $('#sound-toggle');
  button.innerHTML = `${state.sound ? '🔊' : '🔔'} <span>${state.sound ? 'الصوت مفعّل' : 'الصوت'}</span>`;
  button.classList.toggle('sound-on', state.sound);
  if (state.sound) { playTone(); toast('تم تفعيل التنبيه الصوتي'); } else toast('تم إيقاف الصوت');
});
$('#scan-now').addEventListener('click', async () => {
  const button = $('#scan-now'); button.disabled = true;
  try { await fetch('/api/scan', {method:'POST'}); toast('بدأ فحص Binance Alpha'); }
  finally { setTimeout(() => { button.disabled = false; }, 2500); }
});
const modal = $('#settings-modal');
$('#settings-open').addEventListener('click', () => modal.classList.remove('hidden'));
modal.querySelectorAll('[data-close]').forEach(node => node.addEventListener('click', () => modal.classList.add('hidden')));
$('#modal-threshold').addEventListener('change', async e => { try { await saveThreshold(e.target.value); } catch (err) { $('#settings-message').textContent = err.message; } });
$('#settings-save').addEventListener('click', async () => {
  const message = $('#settings-message'); message.textContent = 'جارٍ حفظ إعداد Telegram وإرسال رسالة اختبار...';
  try {
    const response = await fetch('/api/telegram', {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({token:$('#telegram-token').value,chat_id:$('#telegram-chat').value})});
    const data = await response.json(); if (!response.ok) throw new Error(data.error || 'تعذر الحفظ');
    $('#telegram-token').value = ''; message.textContent = data.connected ? 'تم الربط. تحقق من وصول رسالة الاختبار إلى Telegram.' : 'تم حفظ الإعدادات.';
    toast(data.connected ? 'تم ربط Telegram' : 'تم حفظ الإعدادات');
  } catch (error) { message.textContent = error.message; }
});
$('#telegram-clear').addEventListener('click', async () => {
  const message = $('#settings-message');
  try { await fetch('/api/telegram',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({token:'',chat_id:''})}); $('#telegram-token').value=''; $('#telegram-chat').value=''; message.textContent='تم فصل Telegram.'; toast('تم فصل Telegram'); }
  catch (_) { message.textContent='تعذر فصل Telegram'; }
});
refresh(); setInterval(refresh, 5000);
