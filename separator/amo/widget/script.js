define(['jquery'], function ($) {
  'use strict';

  var BACKEND = '__BACKEND__';
  var TELEPHONY = __TELEPHONY__;
  var ICE_TIMEOUT = 3000;
  var SESSION_RETRY = 2000;
  var SESSION_ATTEMPTS = 30;  // about a minute of waiting for the installation
  var TICKET_ATTEMPTS = 12;   // ticket 404 "integration is not installed": about a minute, then stop
  var LINE_KEY = 'separator_amo_line';
  var DIAL_ERRORS = {permission: 'no_permission', limit: 'limit', expired: 'expired', busy: 'busy'};

  return function () {
    var self = this;
    var ws = null;
    var pingTimer = null;
    var reconnectDelay = 5000;
    var notInstalled = 0;  // ticket answers 404 in a row
    var stopped = false;   // the integration is removed: no reconnects until the page is reloaded
    var ringing = {};      // call_id -> incoming event
    var current = null;    // {id, pc, local, remote, recorder, chunks, ctx, outgoing}
    var lines = [];        // numbers this account can call from: [{id, phone, record}]
    var cancelledDial = false;  // outgoing call cancelled before the server returned its id
    var ringer = null;
    var $panel = null;

    function t(key) {
      var phone = self.i18n('phone') || {};
      return phone[key] || key;
    }

    // ---------- UI ----------
    function panel() {
      if ($panel) {
        return $panel;
      }
      $panel = $(
        '<div id="separator-phone" style="position:fixed;right:20px;bottom:20px;z-index:10000;width:280px;' +
        'background:#fff;color:#2e3640;border-radius:8px;box-shadow:0 4px 18px rgba(0,0,0,.25);' +
        'font:14px/1.4 sans-serif;padding:14px;display:none">' +
        '<div class="sp-title" style="font-weight:600;margin-bottom:4px"></div>' +
        '<div class="sp-who" style="margin-bottom:2px"></div>' +
        '<div class="sp-line" style="color:#8a96a3;font-size:12px;margin-bottom:10px"></div>' +
        '<div class="sp-buttons" style="display:flex;gap:8px"></div>' +
        '</div>'
      );
      $('body').append($panel);
      return $panel;
    }

    function button(label, color, handler) {
      return $('<button type="button" style="flex:1;border:0;border-radius:4px;padding:8px;color:#fff;cursor:pointer"></button>')
        .css('background', color).text(label).on('click', handler);
    }

    function show(title, event, buttons) {
      var $p = panel();
      $p.find('.sp-title').text(title);
      $p.find('.sp-who').text(event ? ((event.name ? event.name + ' · ' : '') + '+' + String(event.phone).replace(/^\+/, '')) : '');
      $p.find('.sp-line').text(event && event.line ? 'WhatsApp ' + event.line : '');
      $p.find('.sp-buttons').empty().append(buttons || []);
      $p.show();
    }

    function hide() {
      if ($panel) {
        $panel.hide();
      }
    }

    function flash(text) {
      show(text, null, []);
      setTimeout(function () {
        if (!current && !Object.keys(ringing).length) {
          hide();
        }
      }, 3000);
    }

    function startRinging() {
      if (ringer) {
        return;
      }
      try {
        var ctx = new (window.AudioContext || window.webkitAudioContext)();
        var on = true;
        ringer = {ctx: ctx, timer: setInterval(function () {
          if (!on) { on = true; return; }
          on = false;
          var osc = ctx.createOscillator();
          var gain = ctx.createGain();
          osc.frequency.value = 440;
          gain.gain.value = 0.08;
          osc.connect(gain).connect(ctx.destination);
          osc.start();
          osc.stop(ctx.currentTime + 1);
        }, 1000)};
      } catch (e) {
        ringer = null;
      }
    }

    function stopRinging() {
      if (ringer) {
        clearInterval(ringer.timer);
        ringer.ctx.close();
        ringer = null;
      }
    }

    function showNextRinging() {
      var ids = Object.keys(ringing);
      if (!ids.length) {
        stopRinging();
        if (!current) {
          hide();
        }
        return;
      }
      var event = ringing[ids[0]];
      startRinging();
      show(t('incoming'), event, [
        button(t('answer'), '#4caf50', function () { answer(event); }),
        button(t('decline'), '#f44336', function () { delete ringing[event.call_id]; showNextRinging(); })
      ]);
    }

    // ---------- WebSocket ----------
    function connect() {
      self.$authorizedAjax({url: BACKEND + '/amo/widget/ticket/', method: 'POST', dataType: 'json'})
        .done(function (resp) {
          notInstalled = 0;
          ws = new WebSocket(resp.ws_url);
          var socket = ws;
          var lastPong = Date.now();
          ws.onopen = function () {
            reconnectDelay = 5000;
            pingTimer = setInterval(function () {
              // A socket can stay open while the server no longer delivers to it: reconnect on missing pongs.
              if (Date.now() - lastPong > 60000) {
                socket.close();
                return;
              }
              send({type: 'ping', call_id: current && current.answered ? current.id : ''});
            }, 20000);
          };
          ws.onmessage = function (msg) {
            var data;
            lastPong = Date.now();
            try { data = JSON.parse(msg.data); } catch (e) { return; }
            onEvent(data);
          };
          ws.onclose = function () {
            clearInterval(pingTimer);
            ws = null;
            if (!stopped) {
              setTimeout(connect, reconnectDelay);
            }
          };
        })
        .fail(function (xhr) {
          // 404: the integration is not installed. Right after "Install" that lasts until the OAuth redirect reaches
          // our server, so keep asking for about a minute; after that the integration was removed: stop.
          if (xhr && xhr.status === 404) {
            notInstalled += 1;
            if (notInstalled >= TICKET_ATTEMPTS) {
              stop();
            } else {
              setTimeout(connect, SESSION_RETRY * 2);
            }
            return;
          }
          reconnectDelay = Math.min(reconnectDelay * 2, 60000);
          setTimeout(connect, reconnectDelay);
        });
    }

    function stop() {
      // The integration was removed from amoCRM: drop calls and the socket; a later render may connect again.
      stopped = true;
      window.__separatorPhone = false;
      ringing = {};
      stopRinging();
      if (current) {
        release();
      }
      hide();
      if (ws) {
        ws.close();
      }
    }

    function send(data) {
      if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify(data));
      }
    }

    function onEvent(data) {
      if (data.type === 'uninstalled') {
        stop();
      } else if (data.type === 'lines') {
        lines = data.lines || [];
      } else if (data.type === 'dialing') {
        if (current && current.outgoing && !current.id) {
          current.id = data.call_id;
        } else if (cancelledDial) {
          send({type: 'hangup', call_id: data.call_id});
        }
        cancelledDial = false;
      } else if (data.type === 'dial_failed') {
        cancelledDial = false;
        if (current && current.outgoing) {
          release();
        }
        flash(t(DIAL_ERRORS[data.error] || 'dial_failed'));
      } else if (data.type === 'ringing') {
        if (current && current.outgoing && (!current.id || current.id === data.call_id)) {
          show(t('calling'), current.event, [button(t('cancel'), '#f44336', cancelOutgoing)]);
        }
      } else if (data.type === 'remote_answer') {
        remoteAnswer(data);
      } else if (data.type === 'incoming') {
        ringing[data.call_id] = data;
        if (!current) {
          showNextRinging();
        }
      } else if (data.type === 'taken') {
        // The broadcast to all softphones carries the operator; the reply to a late answer has none.
        var mine = current && current.id === data.call_id;
        delete ringing[data.call_id];
        if (mine && data.operator === undefined) {
          finish(data.call_id);
          flash(t('taken'));
        } else if (!mine) {
          showNextRinging();
        }
      } else if (data.type === 'accepted') {
        if (current && current.id === data.call_id) {
          current.answered = true;
          if (current.outgoing) {
            startRecording();
          }
          show(t('in_call'), current.event, [button(t('hangup'), '#f44336', hangup)]);
        }
      } else if (data.type === 'failed') {
        finish(data.call_id);
        flash(t('failed'));
      } else if (data.type === 'ended') {
        var rejected = data.reason === 'rejected' && current && current.id === data.call_id;
        delete ringing[data.call_id];
        finish(data.call_id);
        if (rejected) {
          flash(t('rejected'));
        } else {
          showNextRinging();
        }
      }
    }

    // ---------- Call ----------
    function waitIce(pc) {
      return new Promise(function (resolve) {
        if (pc.iceGatheringState === 'complete') {
          return resolve();
        }
        var timer = setTimeout(resolve, ICE_TIMEOUT);
        pc.addEventListener('icegatheringstatechange', function () {
          if (pc.iceGatheringState === 'complete') {
            clearTimeout(timer);
            resolve();
          }
        });
      });
    }

    function answer(event) {
      delete ringing[event.call_id];
      stopRinging();
      show(t('connecting'), event, []);
      var stage = 'microphone';
      function fail(error) {
        var text = (error && (error.name + ': ' + error.message)) || String(error);
        send({type: 'client_error', call_id: event.call_id, stage: stage, error: text.slice(0, 200),
          offer: stage === 'microphone' ? '' : String(event.sdp || '').slice(0, 4000)});
        if (current && current.id === event.call_id) {
          finish(event.call_id);
        }
        flash(stage === 'microphone' ? t('no_mic') : t('failed') + ' (' + stage + ')');
      }
      navigator.mediaDevices.getUserMedia({audio: true}).then(function (local) {
        stage = 'peer';
        var pc = peer(local, {id: event.call_id, event: event});
        stage = 'offer';
        return pc.setRemoteDescription({type: 'offer', sdp: event.sdp})
          .then(function () { stage = 'answer'; return pc.createAnswer(); })
          .then(function (desc) { stage = 'local'; return pc.setLocalDescription(desc); })
          .then(function () { stage = 'ice'; return waitIce(pc); })
          .then(function () {
            send({type: 'answer', call_id: event.call_id, sdp: pc.localDescription.sdp});
          });
      }).catch(fail);
    }

    function peer(local, call) {
      // One RTCPeerConnection per call, incoming or outgoing; becomes `current`.
      var pc = new RTCPeerConnection();
      call.pc = pc;
      call.local = local;
      call.remote = new MediaStream();
      current = call;
      local.getTracks().forEach(function (track) { pc.addTrack(track, local); });
      pc.oniceconnectionstatechange = function () {
        // Media is gone: free the WhatsApp line instead of leaving the call hanging.
        if (pc.iceConnectionState === 'failed' && current && current.pc === pc) {
          hangup();
        }
      };
      pc.ontrack = function (e) {
        if (!current || current.pc !== pc) {
          return;
        }
        current.remote.addTrack(e.track);
        var audio = new Audio();
        audio.srcObject = current.remote;
        audio.play();
        current.audio = audio;
        // An outgoing call gets its media before the client picks up: it is recorded from 'accepted'.
        if (!current.outgoing) {
          startRecording();
        }
      };
      return pc;
    }

    function hangup() {
      if (current && current.id) {
        send({type: 'hangup', call_id: current.id});
      }
    }

    // ---------- Outgoing call ----------
    function dial(to) {
      var number = String(to || '').replace(/[^\d+]/g, '');
      if (!number) {
        return;
      }
      if (current) {
        flash(t('busy'));
        return;
      }
      if (!ws || ws.readyState !== WebSocket.OPEN) {
        flash(t('dial_failed'));
        return;
      }
      if (!lines.length) {
        flash(t('no_lines'));
        return;
      }
      if (lines.length === 1) {
        startDial(number, lines[0]);
        return;
      }
      var saved = null;
      try { saved = window.localStorage.getItem(LINE_KEY); } catch (e) { saved = null; }
      var $select = $('<select style="width:100%;margin-top:4px;padding:4px"></select>');
      lines.forEach(function (line) {
        $select.append($('<option></option>').val(String(line.id)).text(line.phone));
      });
      if (saved && lines.some(function (line) { return String(line.id) === saved; })) {
        $select.val(saved);
      }
      show(t('outgoing'), {phone: number}, [
        button(t('call'), '#4caf50', function () {
          var id = $select.val();
          startDial(number, lines.filter(function (line) { return String(line.id) === id; })[0] || lines[0]);
        }),
        button(t('cancel'), '#8a96a3', function () { hide(); })
      ]);
      panel().find('.sp-line').empty().append($('<div></div>').text(t('from_line')), $select);
    }

    function startDial(number, line) {
      try { window.localStorage.setItem(LINE_KEY, String(line.id)); } catch (e) { /* private mode */ }
      var event = {phone: number, line: line.phone, record: line.record};
      var stage = 'microphone';
      cancelledDial = false;
      show(t('connecting'), event, [button(t('cancel'), '#f44336', cancelOutgoing)]);
      navigator.mediaDevices.getUserMedia({audio: true}).then(function (local) {
        stage = 'peer';
        var pc = peer(local, {id: null, event: event, outgoing: true});
        stage = 'offer';
        return pc.createOffer()
          .then(function (desc) { stage = 'local'; return pc.setLocalDescription(desc); })
          .then(function () { stage = 'ice'; return waitIce(pc); })
          .then(function () {
            if (current && current.pc === pc) {
              send({type: 'dial', to: number, sdp: pc.localDescription.sdp, line: line.id});
            }
          });
      }).catch(function () {
        if (current && current.outgoing && !current.id) {
          release();
        }
        flash(stage === 'microphone' ? t('no_mic') : t('dial_failed'));
      });
    }

    function remoteAnswer(data) {
      if (!current || !current.outgoing || (current.id && current.id !== data.call_id)) {
        return;
      }
      current.id = current.id || data.call_id;
      var pc = current.pc;
      pc.setRemoteDescription({type: 'answer', sdp: data.sdp}).catch(function (error) {
        send({type: 'client_error', call_id: data.call_id, stage: 'answer',
          error: ((error && (error.name + ': ' + error.message)) || String(error)).slice(0, 200), offer: ''});
        if (current && current.pc === pc) {
          hangup();
        }
      });
    }

    function cancelOutgoing() {
      if (!current || !current.outgoing) {
        return;
      }
      if (current.id) {
        send({type: 'hangup', call_id: current.id});
      } else {
        cancelledDial = true;
      }
      release();
    }

    function startRecording() {
      if (!current || current.recorder || !window.MediaRecorder || current.event.record === false) {
        return;
      }
      var ctx = new (window.AudioContext || window.webkitAudioContext)();
      var mix = ctx.createMediaStreamDestination();
      ctx.createMediaStreamSource(current.local).connect(mix);
      ctx.createMediaStreamSource(current.remote).connect(mix);
      var recorder = new MediaRecorder(mix.stream, {mimeType: 'audio/webm;codecs=opus'});
      var chunks = [];
      var callId = current.id;
      recorder.ondataavailable = function (e) { if (e.data.size) { chunks.push(e.data); } };
      recorder.onstop = function () {
        ctx.close();
        if (!chunks.length) {
          return;
        }
        var form = new FormData();
        form.append('file', new Blob(chunks, {type: 'audio/webm'}), 'call.webm');
        self.$authorizedAjax({
          url: BACKEND + '/amo/calls/' + callId + '/recording/',
          method: 'POST',
          data: form,
          processData: false,
          contentType: false
        });
      };
      recorder.start(1000);
      current.recorder = recorder;
      current.ctx = ctx;
    }

    function finish(callId) {
      if (!current || current.id !== callId) {
        return;
      }
      release();
    }

    function release() {
      if (current.recorder && current.recorder.state !== 'inactive') {
        current.recorder.stop();
      }
      current.local.getTracks().forEach(function (track) { track.stop(); });
      current.pc.close();
      if (current.audio) {
        current.audio.srcObject = null;
      }
      current = null;
      hide();
    }

    window.addEventListener('pagehide', function () {
      // Closing or reloading the page drops the media: end the call so the line is not left busy.
      if (current && current.id && (current.answered || current.outgoing)) {
        send({type: 'hangup', call_id: current.id});
      }
    });

    this.callbacks = {
      render: function () {
        if (TELEPHONY && !window.__separatorPhone) {
          window.__separatorPhone = true;
          window.__separatorPhoneDial = dial;
          stopped = false;
          notInstalled = 0;
          connect();
        }
        return true;
      },
      init: function () {
        // Click on a phone number in amoCRM: call it over WhatsApp from the widget that holds the socket.
        if (TELEPHONY && self.add_action) {
          self.add_action('phone', function (data) {
            if (window.__separatorPhoneDial) {
              window.__separatorPhoneDial(data && data.value);
            }
          });
        }
        return true;
      },
      bind_actions: function () { return true; },
      settings: function ($modal_body) {
        // Integration window in amoCRM: our connect page in a frame. Its signed token replaces cookies and is
        // POSTed into the frame, so it never appears in a URL.
        var $box = ($modal_body && $modal_body.length ? $modal_body : $('.widget_settings_block'));
        var frameName = 'separator-connect-' + Date.now();
        var $frame = $('<iframe style="width:100%;height:230px;border:0;display:none"></iframe>').attr('name', frameName);
        var texts = self.i18n('settings') || {};
        var $status = $('<div style="padding:24px 0;text-align:center;color:#8a96a3"></div>')
          .append('<style>@keyframes sp-spin{to{transform:rotate(360deg)}}</style>')
          .append('<span style="display:inline-block;width:14px;height:14px;margin-right:8px;vertical-align:middle;' +
                  'border:2px solid #c5ccd3;border-top-color:#4c8bf7;border-radius:50%;animation:sp-spin 1s linear infinite"></span>')
          .append($('<span style="vertical-align:middle"></span>').text(texts.connecting || ''));
        $box.prepend($frame).prepend($status);
        window.addEventListener('message', function (e) {
          if (e.origin === BACKEND && $frame[0].contentWindow === e.source && e.data && e.data.separatorFrameHeight) {
            $frame.css('height', Math.min(e.data.separatorFrameHeight + 4, 1200) + 'px');
          }
        });
        var attempts = 0;
        function load() {
          self.$authorizedAjax({url: BACKEND + '/amo/widget/session/', method: 'POST', dataType: 'json'})
            .done(function (resp) {
              var $form = $('<form method="POST" style="display:none"></form>').attr({action: resp.url, target: frameName})
                .append($('<input type="hidden" name="token">').val(resp.token));
              $('body').append($form);
              $form[0].submit();
              $status.remove();
              $frame.css('display', 'block');
              setTimeout(function () { $form.remove(); }, 1000);
            })
            .fail(function () {
              // Right after "Install" amoCRM still saves the widget and refuses the disposable token (400), and our
              // server learns of the installation only from the OAuth redirect (404 until then). Keep asking while
              // the window is open, so the settings appear without reloading the page.
              attempts += 1;
              if (attempts < SESSION_ATTEMPTS && $.contains(document, $frame[0])) {
                setTimeout(load, SESSION_RETRY);
              } else {
                $frame.remove();
                $status.empty().text(texts.failed || '');
              }
            });
        }
        load();
        return true;
      },
      onSave: function () { return true; },
      onSource: function () { return true; },
      destroy: function () {}
    };
    return this;
  };
});
