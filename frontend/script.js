(() => {
  'use strict';

  const $ = (selector) => document.querySelector(selector);
  const $$ = (selector) => Array.from(document.querySelectorAll(selector));
  const config = window.LOONSAFE_SUPABASE_CONFIG || {};
  const state = {
    backendUrl: localStorage.getItem('loonsafe.backendUrl') || 'http://127.0.0.1:8765',
    token: sessionStorage.getItem('loonsafe.token') || '',
    backendOnline: false,
    connection: { connected: false },
    detector: {},
    localEvent: null,
    cloudEvent: null,
    supabase: null,
    lastUploadAttempt: { id: '', at: 0 },
    syncBusy: false,
    statusBusy: false,
  };

  const apiUrl = (path) => `${state.backendUrl.replace(/\/+$/, '')}/api${path}`;
  const hasLocalCredentials = () => Boolean(state.backendUrl && state.token);
  const hasCloudConfig = () => Boolean(config.url && config.publishableKey && window.supabase?.createClient);

  function localApi(path, options = {}) {
    if (!hasLocalCredentials()) return Promise.reject(new Error('Enter the Python service URL and local access token in Controller settings.'));
    const headers = new Headers(options.headers || {});
    headers.set('Authorization', `Bearer ${state.token}`);
    if (options.body) headers.set('Content-Type', 'application/json');
    return fetch(apiUrl(path), { ...options, headers, cache: 'no-store' }).then(async (response) => {
      let data = {};
      try { data = await response.json(); } catch { /* no JSON body */ }
      if (!response.ok) throw new Error(data.error || `Python service returned ${response.status}.`);
      return data;
    });
  }

  function displayDate(value) {
    const date = value ? new Date(value) : null;
    if (!date || Number.isNaN(date.getTime())) return '—';
    return new Intl.DateTimeFormat(undefined, {
      year: 'numeric', month: 'short', day: 'numeric',
      hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false,
    }).format(date);
  }

  function showNewestEvent() {
    const local = state.localEvent;
    const cloud = state.cloudEvent;
    let event = local;
    if (cloud && (!local || new Date(cloud.detected_at) > new Date(local.detected_at))) event = cloud;
    if (!event) {
      $('#earthquake-time').textContent = 'Waiting for first event';
      $('#earthquake-magnitude').textContent = '—';
      return;
    }
    $('#earthquake-time').textContent = displayDate(event.detected_at);
    const magnitude = Number(event.magnitude);
    $('#earthquake-magnitude').textContent = Number.isFinite(magnitude) ? magnitude.toFixed(1) : '—';
  }

  function setPythonState(online) {
    state.backendOnline = online;
    if (!online) {
      state.connection = { connected: false };
      renderHardwareStatus();
    }
  }

  function renderHardwareStatus() {
    const connected = Boolean(state.connection?.connected);
    $('#arduino-led').classList.toggle('connected', connected);
    $('#hardware-status').classList.toggle('online', connected);
    $('#hardware-status').querySelector('span').textContent = connected
      ? `${state.connection.mode === 'bluetooth' ? 'HC-05' : 'Arduino'} · ${state.connection.port}`
      : 'Not connected';
    $('#disconnect-hardware').disabled = !connected;
    $('#connect-hardware').disabled = !state.backendOnline || connected;
    $$('.control-button').forEach((button) => { button.disabled = !connected || !state.backendOnline; });
  }

  function showToast(message, error = false) {
    const toast = document.createElement('div');
    toast.className = `toast${error ? ' error' : ''}`;
    toast.textContent = message;
    $('#toast-region').append(toast);
    window.setTimeout(() => toast.remove(), 3500);
  }

  function initSupabase() {
    if (!config.url || !config.publishableKey) {
      $('#supabase-status').textContent = 'Supabase not configured · showing local event';
      return;
    }
    if (!window.supabase?.createClient) {
      $('#supabase-status').textContent = 'Supabase client could not load';
      return;
    }
    try {
      state.supabase = window.supabase.createClient(config.url, config.publishableKey);
      $('#supabase-status').textContent = 'Supabase connected';
      $('#cloud-dot').classList.add('connected');
      fetchCloudEvent();
    } catch (error) {
      $('#supabase-status').textContent = `Supabase setup error: ${error.message}`;
    }
  }

  async function fetchCloudEvent() {
    if (!state.supabase || state.syncBusy) return;
    state.syncBusy = true;
    try {
      const { data, error } = await state.supabase
        .from(config.table || 'earthquake_events')
        .select('detected_at,magnitude')
        .order('detected_at', { ascending: false })
        .limit(1)
        .maybeSingle();
      if (error) throw error;
      if (data) state.cloudEvent = data;
      showNewestEvent();
      $('#supabase-status').textContent = data ? 'Supabase connected · latest event loaded' : 'Supabase connected · no events yet';
    } catch (error) {
      $('#supabase-status').textContent = `Supabase read failed: ${error.message}`;
      $('#cloud-dot').classList.remove('connected');
    } finally {
      state.syncBusy = false;
    }
  }

  async function saveCloudEvent(event) {
    if (!state.supabase || !event?.id) return;
    const savedId = localStorage.getItem('loonsafe.lastSupabaseEventId');
    if (savedId === event.id || state.lastUploadAttempt.id === event.id && Date.now() - state.lastUploadAttempt.at < 30000) return;
    state.lastUploadAttempt = { id: event.id, at: Date.now() };
    try {
      const { error } = await state.supabase
        .from(config.table || 'earthquake_events')
        .upsert({ event_id: event.id, detected_at: event.detected_at, magnitude: event.magnitude }, { onConflict: 'event_id', ignoreDuplicates: true });
      if (error) throw error;
      localStorage.setItem('loonsafe.lastSupabaseEventId', event.id);
      $('#supabase-status').textContent = 'Earthquake record saved to Supabase';
      await fetchCloudEvent();
    } catch (error) {
      $('#supabase-status').textContent = `Supabase save failed: ${error.message}`;
    }
  }

  async function refreshLocalStatus() {
    if (!hasLocalCredentials() || state.statusBusy) return;
    state.statusBusy = true;
    try {
      const data = await localApi('/status');
      setPythonState(true);
      state.connection = data.connection || { connected: false };
      state.detector = data.detector || {};
      $('#camera-state').textContent = state.detector.camera_error || (state.detector.camera_available ? 'Laptop shake detection is running' : 'Python connected · waiting for camera');
      $('#camera-dot').classList.toggle('connected', Boolean(state.detector.camera_available));
      if (data.last_earthquake) {
        state.localEvent = data.last_earthquake;
        saveCloudEvent(data.last_earthquake);
      }
      showNewestEvent();
      renderHardwareStatus();
    } catch (error) {
      setPythonState(false);
      $('#backend-error').textContent = error.message;
    } finally {
      state.statusBusy = false;
    }
  }

  async function refreshPorts() {
    try {
      const data = await localApi('/ports');
      const list = $('#available-ports');
      list.replaceChildren();
      (data.ports || []).forEach((port) => {
        const option = document.createElement('option');
        option.value = port.device;
        option.label = port.description || 'Serial device';
        list.append(option);
      });
      showToast(data.ports?.length ? `Found ${data.ports.length} serial port(s).` : 'No serial ports found; enter the COM port manually.', !data.ports?.length);
    } catch (error) { $('#connection-error').textContent = error.message; }
  }

  async function connectArduino() {
    const port = $('#serial-port').value.trim();
    if (!port) { $('#connection-error').textContent = 'Enter the Arduino COM port.'; return; }
    $('#connection-error').textContent = '';
    try {
      await localApi('/connect', {
        method: 'POST',
        body: JSON.stringify({ mode: $('#connection-type').value, port, baudrate: 9600 }),
      });
      showToast(`Arduino connected on ${port}.`);
      await refreshLocalStatus();
    } catch (error) { $('#connection-error').textContent = error.message; }
  }

  async function disconnectArduino() {
    try {
      await localApi('/disconnect', { method: 'POST', body: '{}' });
      showToast('Arduino disconnected.');
      await refreshLocalStatus();
    } catch (error) { $('#connection-error').textContent = error.message; }
  }

  async function sendManualCommand(command) {
    const labels = { F: 'OPEN', B: 'CLOSE', S: 'STOP' };
    try {
      await localApi('/command', { method: 'POST', body: JSON.stringify({ command }) });
      $('#command-result').textContent = `${labels[command]} command sent · ${displayDate(new Date().toISOString())}`;
      showToast(`${labels[command]} command sent.`);
      await refreshLocalStatus();
    } catch (error) { showToast(error.message, true); }
  }

  function navigate(page) {
    const selected = page === 'controller' ? 'controller' : 'dashboard';
    $$('.page').forEach((item) => item.classList.toggle('active', item.id === `page-${selected}`));
    $$('.nav-button').forEach((item) => item.classList.toggle('active', item.dataset.page === selected));
    window.scrollTo({ top: 0, behavior: 'smooth' });
  }

  function initialize() {
    $('#backend-url').value = state.backendUrl;
    $('#backend-token').value = state.token;
    $$('.nav-button').forEach((button) => button.addEventListener('click', () => navigate(button.dataset.page)));
    $('#save-backend').addEventListener('click', async () => {
      const url = $('#backend-url').value.trim().replace(/\/+$/, '');
      const token = $('#backend-token').value.trim();
      if (!/^https?:\/\//i.test(url) || !token) {
        $('#backend-error').textContent = 'Enter a full Python service URL and the local access token.';
        return;
      }
      state.backendUrl = url;
      state.token = token;
      localStorage.setItem('loonsafe.backendUrl', url);
      sessionStorage.setItem('loonsafe.token', token);
      $('#backend-error').textContent = 'Connecting…';
      await refreshLocalStatus();
      $('#backend-error').textContent = state.backendOnline ? '' : 'Check the Python URL, token, and allowed website origin.';
      if (state.backendOnline) showToast('Connected to the local Python service.');
    });
    $('#refresh-ports').addEventListener('click', refreshPorts);
    $('#connect-hardware').addEventListener('click', connectArduino);
    $('#disconnect-hardware').addEventListener('click', disconnectArduino);
    $$('.control-button').forEach((button) => button.addEventListener('click', () => sendManualCommand(button.dataset.command)));
    $('#connection-type').addEventListener('change', () => {
      $('#port-hint').textContent = $('#connection-type').value === 'bluetooth'
        ? 'Select the paired HC-05 SPP COM port. Baud rate is fixed at 9600.'
        : 'Select the Uno USB COM port. Baud rate is fixed at 9600.';
    });
    initSupabase();
    refreshLocalStatus();
    window.setInterval(refreshLocalStatus, 1500);
    window.setInterval(fetchCloudEvent, 10000);
  }

  initialize();
})();
