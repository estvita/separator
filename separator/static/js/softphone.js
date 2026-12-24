/* WhatsApp browser softphone (/waba/phone/): separator.waba.softphone on the server side.
 * One WebSocket per page; one RTCPeerConnection per call. The page answers calls of its operator's numbers,
 * places outgoing calls and uploads the recording of answered calls. */
(function () {
  'use strict';

  var body = document.body;
  var texts = JSON.parse(document.getElementById('softphone-texts').textContent);
  var SESSION_KEY = 'waba-phone-session';
  var session = body.dataset.session || '';
  try {
    if (session) {
      window.sessionStorage.setItem(SESSION_KEY, session);
    } else {
      session = window.sessionStorage.getItem(SESSION_KEY) || '';
    }
  } catch (e) { /* storage may be blocked in a frame: the token in the page is enough */ }
  if (window.history && window.location.search.indexOf('t=') !== -1) {
    // The ticket is single-purpose: keep it out of the address bar and history.
    var params = new URLSearchParams(window.location.search);
    params.delete('t');
    var query = params.toString();
    window.history.replaceState(null, '', window.location.pathname + (query ? '?' + query : ''));
  }

  var $ = function (id) { return document.getElementById(id); };
  var ws = null;
  var pingTimer = null;
  var reconnectTimer = null;
  var lines = [];
  var wantRing = false;  // a call rings: start the sound as soon as the browser allows it
  var CLOSE_NO_ACCESS = 4403;  // separator.waba.consumers.CLOSE_NO_ACCESS
  var ringing = {};      // call_id -> incoming event
  var current = null;    // {id, pc, local, remote, outgoing, event, startedAt, recorder}
  var cancelledDial = false;
  var ringer = null;
  var audioCtx = null;
  var timerHandle = null;

  // ---------- UI ----------
  function state(text, kind) {
    var el = $('sp-state');
    el.textContent = text;
    el.className = 'badge text-bg-' + (kind || 'secondary');
  }

  function message(text, kind) {
    var el = $('sp-message');
    el.textContent = text || '';
    el.className = 'small mt-2 ' + (kind === 'error' ? 'text-danger' : 'text-muted');
  }

  function button(label, kind, handler) {
    var el = document.createElement('button');
    el.type = 'button';
    el.className = 'btn btn-' + kind;
    el.textContent = label;
    el.addEventListener('click', handler);
    return el;
  }

  function lineLabel(id) {
    var line = lines.filter(function (item) { return String(item.id) === String(id); })[0];
    return line ? texts.line + ': ' + line.phone : '';
  }

  function renderRinging() {
    var box = $('sp-ringing');
    box.textContent = '';
    var ids = Object.keys(ringing);
    ids.forEach(function (id) {
      var event = ringing[id];
      var card = document.createElement('div');
      card.className = 'card border-success mb-2 sp-ring';
      var inner = document.createElement('div');
      inner.className = 'card-body';
      var title = document.createElement('div');
      title.className = 'small text-success';
      title.textContent = texts.incoming;
      var name = document.createElement('div');
      name.className = 'h5 mb-0';
      name.textContent = event.name || event.phone;
      var phone = document.createElement('div');
      phone.className = 'text-muted';
      phone.textContent = event.name ? event.phone : '';
      var line = document.createElement('div');
      line.className = 'small text-muted';
      line.textContent = texts.line + ': ' + event.line;
      var buttons = document.createElement('div');
      buttons.className = 'd-flex gap-2 mt-3';
      var answerButton = button(texts.answer, 'success', function () { answer(event); });
      answerButton.disabled = !!current;
      buttons.appendChild(answerButton);
      buttons.appendChild(button(texts.decline, 'outline-danger', function () {
        delete ringing[id];
        renderRinging();
      }));
      [title, name, phone, line, buttons].forEach(function (el) { inner.appendChild(el); });
      card.appendChild(inner);
      box.appendChild(card);
    });
    if (ids.length && !current) {
      startRinging();
    } else {
      stopRinging();
    }
  }

  function showCall(title, event) {
    $('sp-call').classList.remove('d-none');
    $('sp-call-title').textContent = title;
    $('sp-call-name').textContent = event.name || event.phone || '';
    $('sp-call-phone').textContent = event.name ? event.phone : '';
    $('sp-call-line').textContent = event.line ? texts.line + ': ' + event.line : lineLabel(event.line_id);
    $('sp-call-timer').textContent = '';
    var buttons = $('sp-call-buttons');
    buttons.textContent = '';
    buttons.appendChild(button(texts.hangup, 'danger', hangup));
    $('sp-dial-button').disabled = true;
  }

  function hideCall(text) {
    $('sp-call').classList.add('d-none');
    stopTimer();
    $('sp-dial-button').disabled = !lines.length;
    if (text) {
      message(text);
    }
  }

  function startTimer() {
    stopTimer();
    var started = Date.now();
    timerHandle = setInterval(function () {
      var seconds = Math.floor((Date.now() - started) / 1000);
      var mm = String(Math.floor(seconds / 60)).padStart(2, '0');
      var ss = String(seconds % 60).padStart(2, '0');
      $('sp-call-timer').textContent = mm + ':' + ss;
    }, 1000);
  }

  function stopTimer() {
    if (timerHandle) {
      clearInterval(timerHandle);
      timerHandle = null;
    }
  }

  // ---------- Sound and notifications ----------
  function ensureAudio() {
    if (!audioCtx) {
      var Ctx = window.AudioContext || window.webkitAudioContext;
      audioCtx = Ctx ? new Ctx() : null;
    }
    if (audioCtx && !audioCtx.onstatechange) {
      audioCtx.onstatechange = function () {
        if (soundAllowed() && wantRing) {
          startRinging();
        }
        updateSoundPrompt();
      };
    }
    if (audioCtx && audioCtx.state === 'suspended') {
      // Browsers allow sound after a user action; a rejected or pending resume is retried at the next one.
      audioCtx.resume().catch(function () {});
    }
    return audioCtx;
  }

  function soundAllowed() {
    return audioCtx && audioCtx.state === 'running';
  }

  // The browser asks for a user action on every page load, so the prompt cannot be answered once and for all.
  // In a CRM frame it shows only while a call rings without sound; the page on its own also asks for notifications.
  function updateSoundPrompt() {
    var embedded = window.top !== window;
    var needsNotification = !embedded && 'Notification' in window && Notification.permission === 'default';
    var needsSound = !soundAllowed() && (!embedded || wantRing);
    $('sp-sound').classList.toggle('d-none', !needsSound && !needsNotification);
  }

  $('sp-sound-button').addEventListener('click', function () {
    ensureAudio();
    if (window.top === window && 'Notification' in window && Notification.permission === 'default') {
      Notification.requestPermission().then(updateSoundPrompt);
    }
    setTimeout(updateSoundPrompt, 100);
  });

  function startRinging() {
    wantRing = true;
    ensureAudio();
    if (ringer || !soundAllowed()) {
      updateSoundPrompt();
      return;
    }
    var on = true;
    ringer = setInterval(function () {
      if (!on) { on = true; return; }
      on = false;
      var osc = audioCtx.createOscillator();
      var gain = audioCtx.createGain();
      osc.frequency.value = 440;
      gain.gain.value = 0.08;
      osc.connect(gain).connect(audioCtx.destination);
      osc.start();
      osc.stop(audioCtx.currentTime + 1);
    }, 1000);
  }

  function stopRinging() {
    wantRing = false;
    if (ringer) {
      clearInterval(ringer);
      ringer = null;
    }
    updateSoundPrompt();
  }

  function notify(event) {
    if (!document.hidden || window.top !== window || !('Notification' in window) || Notification.permission !== 'granted') {
      return;
    }
    var notification = new Notification(texts.incoming, {body: (event.name ? event.name + ' ' : '') + event.phone, tag: event.call_id});
    notification.onclick = function () { window.focus(); notification.close(); };
  }

  // ---------- WebSocket ----------
  function connect() {
    clearTimeout(reconnectTimer);
    state(texts.connecting, 'secondary');
    fetch(body.dataset.sessionUrl, {method: 'POST', headers: {'X-Phone-Session': session}, credentials: 'same-origin'})
      .then(function (resp) {
        if (resp.status === 401) {
          throw new Error('session');
        }
        if (!resp.ok) {
          throw new Error('http ' + resp.status);
        }
        return resp.json();
      })
      .then(function (data) {
        var socketUrl = new URL(data.ws_url, window.location.href);
        socketUrl.protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
        ws = new WebSocket(socketUrl.toString());
        ws.onopen = function () {
          state(texts.connected, 'success');
          clearInterval(pingTimer);
          pingTimer = setInterval(function () {
            send({type: 'ping', call_id: current && current.id ? current.id : ''});
          }, 20000);
        };
        ws.onmessage = function (msg) {
          try {
            onEvent(JSON.parse(msg.data));
          } catch (e) { /* ignore malformed events */ }
        };
        ws.onclose = function (event) {
          clearInterval(pingTimer);
          ws = null;
          if (event.code === CLOSE_NO_ACCESS) {
            // The operator lost access: reconnecting would not help.
            state(texts.session, 'danger');
            return;
          }
          state(texts.offline, 'warning');
          reconnectTimer = setTimeout(connect, 5000);
        };
      })
      .catch(function (error) {
        if (error.message === 'session') {
          state(texts.session, 'danger');
          return;
        }
        state(texts.offline, 'warning');
        reconnectTimer = setTimeout(connect, 10000);
      });
  }

  function send(data) {
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify(data));
    }
  }

  function onEvent(data) {
    switch (data.type) {
      case 'dial_request':
        // A number clicked in the CRM: the first free softphone of the operator takes it.
        if (!current && lines.length) {
          send({type: 'dial_claim', id: data.id, to: data.to});
        }
        break;
      case 'dial_start':
        if (!current) {
          $('sp-number').value = '+' + data.to;
          dial(data.to, $('sp-line').value);
        }
        break;
      case 'lines':
        setLines(data.lines || []);
        break;
      case 'incoming':
        ringing[data.call_id] = data;
        renderRinging();
        notify(data);
        break;
      case 'taken':
        // The broadcast carries the operator who answered; the reply to our own late answer has none.
        if (current && current.id === data.call_id && data.operator === undefined) {
          finish(texts.taken);
          break;
        }
        if (ringing[data.call_id]) {
          delete ringing[data.call_id];
          renderRinging();
          if (!current || current.id !== data.call_id) {
            message(texts.taken);
          }
        }
        break;
      case 'accepted':
        if (current && current.id === data.call_id) {
          showCall(texts.talking, current.event);
          startTimer();
          startRecording();
        }
        break;
      case 'failed':
        if (current && current.id === data.call_id) {
          release();
          hideCall(texts.failed);
        }
        break;
      case 'dialing':
        if (current && current.outgoing && !current.id) {
          current.id = data.call_id;
          if (cancelledDial) {
            send({type: 'hangup', call_id: current.id});
            release();
            hideCall();
          }
        }
        break;
      case 'ringing':
        if (current && current.id === data.call_id) {
          $('sp-call-title').textContent = texts.ringing;
        }
        break;
      case 'remote_answer':
        remoteAnswer(data);
        break;
      case 'dial_failed':
        if (current && current.outgoing) {
          release();
          hideCall();
        }
        message((texts.errors[data.error] || texts.failed) + (data.message && data.error === 'meta' ? ': ' + data.message : ''), 'error');
        break;
      case 'ended':
        if (ringing[data.call_id]) {
          delete ringing[data.call_id];
          renderRinging();
        }
        if (current && current.id === data.call_id) {
          finish(data.reason === 'rejected' ? texts.rejected : texts.ended);
        }
        break;
      default:
        break;
    }
  }

  function setLines(items) {
    lines = items;
    var select = $('sp-line');
    select.textContent = '';
    lines.forEach(function (line) {
      var option = document.createElement('option');
      option.value = line.id;
      option.textContent = line.phone;
      select.appendChild(option);
    });
    $('sp-line-row').classList.toggle('d-none', lines.length < 2);
    $('sp-no-lines').classList.toggle('d-none', lines.length > 0);
    $('sp-dial-button').disabled = !lines.length || !!current;
  }

  // ---------- WebRTC ----------
  function waitIce(pc) {
    return new Promise(function (resolve) {
      if (pc.iceGatheringState === 'complete') {
        resolve();
        return;
      }
      var done = function () {
        if (pc.iceGatheringState === 'complete') {
          pc.removeEventListener('icegatheringstatechange', done);
          resolve();
        }
      };
      pc.addEventListener('icegatheringstatechange', done);
      setTimeout(resolve, 3000);
    });
  }

  function peer(local, call) {
    var pc = new RTCPeerConnection();
    call.pc = pc;
    call.local = local;
    current = call;
    local.getTracks().forEach(function (track) { pc.addTrack(track, local); });
    pc.ontrack = function (e) {
      call.remote = e.streams[0];
      var audio = $('sp-audio') || document.createElement('audio');
      audio.id = 'sp-audio';
      audio.autoplay = true;
      audio.srcObject = call.remote;
      if (!audio.parentNode) {
        body.appendChild(audio);
      }
    };
    pc.oniceconnectionstatechange = function () {
      if (pc.iceConnectionState === 'failed' && current === call) {
        send({type: 'client_error', call_id: call.id || '', stage: 'ice', error: 'ice failed'});
      }
    };
    return pc;
  }

  function micError(callId, stage, error) {
    send({type: 'client_error', call_id: callId || '', stage: stage, error: String(error && error.message || error)});
    release();
    hideCall(texts.mic);
  }

  function answer(event) {
    if (current) {
      return;
    }
    ensureAudio();
    delete ringing[event.call_id];
    renderRinging();
    var call = {id: event.call_id, event: event, outgoing: false};
    current = call;
    showCall(texts.incoming, event);
    var stage = 'mic';
    navigator.mediaDevices.getUserMedia({audio: true}).then(function (local) {
      var pc = peer(local, call);
      stage = 'remote';
      return pc.setRemoteDescription({type: 'offer', sdp: event.sdp})
        .then(function () { stage = 'answer'; return pc.createAnswer(); })
        .then(function (desc) { stage = 'local'; return pc.setLocalDescription(desc); })
        .then(function () { stage = 'ice'; return waitIce(pc); })
        .then(function () { send({type: 'answer', call_id: event.call_id, sdp: pc.localDescription.sdp}); });
    }).catch(function (error) { micError(event.call_id, stage, error); });
  }

  function dial(to, lineId) {
    if (current) {
      return;
    }
    ensureAudio();
    message('');
    cancelledDial = false;
    var line = lines.filter(function (item) { return String(item.id) === String(lineId); })[0] || lines[0];
    var event = {phone: to, line: line ? line.phone : '', record: line ? line.record : false};
    var call = {id: null, event: event, outgoing: true};
    current = call;
    showCall(texts.calling, event);
    var stage = 'mic';
    navigator.mediaDevices.getUserMedia({audio: true}).then(function (local) {
      var pc = peer(local, call);
      stage = 'offer';
      return pc.createOffer()
        .then(function (desc) { stage = 'local'; return pc.setLocalDescription(desc); })
        .then(function () { stage = 'ice'; return waitIce(pc); })
        .then(function () { send({type: 'dial', to: to, line: line ? line.id : '', sdp: pc.localDescription.sdp}); });
    }).catch(function (error) { micError(null, stage, error); });
  }

  function remoteAnswer(data) {
    if (!current || !current.outgoing || !current.pc) {
      return;
    }
    if (current.id && current.id !== data.call_id) {
      return;
    }
    current.id = current.id || data.call_id;
    current.pc.setRemoteDescription({type: 'answer', sdp: data.sdp}).catch(function (error) {
      send({type: 'client_error', call_id: data.call_id, stage: 'remote', error: String(error && error.message || error)});
    });
  }

  function hangup() {
    if (!current) {
      return;
    }
    if (current.id) {
      send({type: 'hangup', call_id: current.id});
    } else if (current.outgoing) {
      cancelledDial = true;
      return;
    }
    finish(texts.ended);
  }

  function startRecording() {
    if (!current || current.recorder || !window.MediaRecorder || !current.remote || current.event.record === false) {
      return;
    }
    var ctx = ensureAudio();
    if (!ctx) {
      return;
    }
    var mix = ctx.createMediaStreamDestination();
    var sources = [ctx.createMediaStreamSource(current.local), ctx.createMediaStreamSource(current.remote)];
    sources.forEach(function (source) { source.connect(mix); });
    var recorder = new MediaRecorder(mix.stream, {mimeType: 'audio/webm;codecs=opus'});
    var chunks = [];
    var callId = current.id;
    recorder.ondataavailable = function (e) { if (e.data.size) { chunks.push(e.data); } };
    recorder.onstop = function () {
      sources.forEach(function (source) { source.disconnect(); });
      if (!chunks.length || !callId) {
        return;
      }
      var form = new FormData();
      form.append('file', new Blob(chunks, {type: 'audio/webm'}), 'call.webm');
      fetch(body.dataset.recordingUrl.replace('00000000-0000-0000-0000-000000000000', callId), {
        method: 'POST', headers: {'X-Phone-Session': session}, body: form, credentials: 'same-origin'
      });
    };
    recorder.start(1000);
    current.recorder = recorder;
  }

  function finish(text) {
    release();
    hideCall(text);
    renderRinging();
  }

  function release() {
    if (!current) {
      return;
    }
    if (current.recorder && current.recorder.state !== 'inactive') {
      current.recorder.stop();
    }
    if (current.local) {
      current.local.getTracks().forEach(function (track) { track.stop(); });
    }
    if (current.pc) {
      current.pc.close();
    }
    var audio = $('sp-audio');
    if (audio) {
      audio.srcObject = null;
    }
    current = null;
    $('sp-dial-button').disabled = !lines.length;
  }

  window.addEventListener('pagehide', function () {
    if (current && current.id) {
      send({type: 'hangup', call_id: current.id});
    }
  });

  $('sp-dial').addEventListener('submit', function (e) {
    e.preventDefault();
    var to = $('sp-number').value.replace(/\D/g, '');
    if (!to) {
      message(texts.errors.number, 'error');
      return;
    }
    dial(to, $('sp-line').value);
  });

  if (body.dataset.dial) {
    $('sp-number').value = '+' + body.dataset.dial;
  }
  if (window.origin === 'null') {
    // A CRM frame without media access (Twenty before «Enable microphone»): the page has no origin, so it can
    // neither reach its API nor use the microphone. The CRM reloads the frame with access once it is enabled.
    state(texts.micOff, 'warning');
    $('sp-sandboxed').classList.remove('d-none');
    $('sp-dial').classList.add('d-none');
    document.querySelector('header').classList.add('d-none');
    return;
  }
  ensureAudio();
  updateSoundPrompt();
  document.addEventListener('visibilitychange', updateSoundPrompt);
  // Any click or key press in the softphone turns the sound on, without the prompt.
  ['pointerdown', 'keydown'].forEach(function (name) {
    document.addEventListener(name, function () { ensureAudio(); }, true);
  });
  connect();
})();
