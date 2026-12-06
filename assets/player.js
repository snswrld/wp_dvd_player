(function () {
	'use strict';

	var cfg = window.DVDISO || {};

	document.querySelectorAll('.dvdiso').forEach(init);

	function init(root) {
		var video = root.querySelector('video');
		var statusEl = root.querySelector('.dvdiso__status');
		var overlay = root.querySelector('.dvdiso__overlay');
		var startBtn = root.querySelector('.dvdiso__start');
		var remote = root.querySelector('.dvdiso__remote');
		var stage = root.querySelector('.dvdiso__stage');

		var pc = null, ws = null, sess = null, service = '', token = '', running = false, lastMove = 0;

		var KEYS = {
			ArrowUp: 'up', ArrowDown: 'down', ArrowLeft: 'left', ArrowRight: 'right',
			Enter: 'select', Escape: 'back', m: 'menu', M: 'menu',
			' ': 'pause', PageUp: 'prevchapter', PageDown: 'next'
		};

		function setStatus(t) { statusEl.textContent = t || ''; }
		function sleep(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }

		startBtn.addEventListener('click', start);

		async function start() {
			if (running) return;
			running = true;
			startBtn.disabled = true;
			try {
				setStatus('Requesting a session…');
				var headers = { 'Content-Type': 'application/json' };
				if (cfg.nonce) headers['X-WP-Nonce'] = cfg.nonce;
				var r1 = await fetch(cfg.rest, {
					method: 'POST', headers: headers,
					body: JSON.stringify({ src: root.dataset.src, sig: root.dataset.sig })
				});
				var j1 = await r1.json();
				if (!r1.ok) throw new Error(j1.message || 'Could not start a session.');
				service = j1.service; token = j1.token;

				var r2 = await fetch(service + '/api/session', {
					method: 'POST', headers: { Authorization: 'Bearer ' + token }
				});
				var j2 = await r2.json();
				if (!r2.ok) throw new Error(j2.detail || 'The playback server refused the session.');
				sess = j2;

				await waitReady();
				await connectVideo();
				connectControls();

				overlay.hidden = true;
				remote.hidden = false;
				setStatus('');
				root.focus();
			} catch (e) {
				setStatus(e.message || 'Something went wrong.');
				await stop(true);
				startBtn.disabled = false;
				running = false;
			}
		}

		async function waitReady() {
			for (;;) {
				var r = await fetch(service + '/api/session/' + sess.sid + '?key=' + encodeURIComponent(sess.key));
				if (!r.ok) throw new Error('Session lost.');
				var s = await r.json();
				if (s.status === 'ready') return;
				if (s.status === 'error' || s.status === 'ended') throw new Error(s.error || 'Session ended.');
				if (s.status === 'downloading') setStatus('Fetching disc image… ' + Math.round((s.progress || 0) * 100) + '%');
				else setStatus('Starting player…');
				await sleep(1000);
			}
		}

		async function connectVideo() {
			var url = service + '/whep/' + sess.sid + '/whep';
			var lastErr;
			for (var i = 0; i < 12; i++) {
				try { await whep(url); return; } catch (e) { lastErr = e; await sleep(800); }
			}
			throw lastErr || new Error('Could not connect to the video stream.');
		}

		async function whep(url) {
			if (pc) pc.close();
			pc = new RTCPeerConnection({ iceServers: [{ urls: 'stun:stun.l.google.com:19302' }] });
			pc.addTransceiver('video', { direction: 'recvonly' });
			pc.addTransceiver('audio', { direction: 'recvonly' });
			pc.ontrack = function (ev) {
				if (video.srcObject !== ev.streams[0]) video.srcObject = ev.streams[0];
			};
			await pc.setLocalDescription(await pc.createOffer());
			await new Promise(function (resolve) {
				if (pc.iceGatheringState === 'complete') return resolve();
				var t = setTimeout(resolve, 2000);
				pc.addEventListener('icegatheringstatechange', function () {
					if (pc.iceGatheringState === 'complete') { clearTimeout(t); resolve(); }
				});
			});
			var r = await fetch(url, {
				method: 'POST', headers: { 'Content-Type': 'application/sdp' },
				body: pc.localDescription.sdp
			});
			if (!r.ok) throw new Error('Stream not ready (' + r.status + ')');
			await pc.setRemoteDescription({ type: 'answer', sdp: await r.text() });
		}

		function connectControls() {
			var wsUrl = service.replace(/^http/, 'ws') + '/ws/' + sess.sid + '?key=' + encodeURIComponent(sess.key);
			ws = new WebSocket(wsUrl);
			ws.onclose = function () { if (running) { setStatus('Session ended.'); stop(true); } };
		}

		function send(msg) {
			if (ws && ws.readyState === 1) ws.send(JSON.stringify(msg));
		}

		async function stop(silent) {
			var s = sess;
			running = false;
			sess = null;
			if (ws) { ws.onclose = null; ws.close(); ws = null; }
			if (pc) { pc.close(); pc = null; }
			video.srcObject = null;
			if (s && service) {
				try { await fetch(service + '/api/session/' + s.sid + '?key=' + encodeURIComponent(s.key), { method: 'DELETE' }); } catch (e) { /* ignore */ }
			}
			overlay.hidden = false;
			remote.hidden = true;
			startBtn.disabled = false;
			if (!silent) setStatus('');
		}

		// Remote buttons
		remote.addEventListener('click', function (ev) {
			var b = ev.target.closest('button');
			if (!b) return;
			if (b.dataset.cmd) send({ cmd: b.dataset.cmd });
			else if (b.dataset.act === 'fullscreen') toggleFullscreen();
			else if (b.dataset.act === 'stop') stop();
		});

		// Keyboard
		root.addEventListener('keydown', function (ev) {
			if (!running || !ws) return;
			// Let focused remote buttons handle their own Space/Enter activation.
			if (ev.target.closest('.dvdiso__remote button') && (ev.key === ' ' || ev.key === 'Enter')) return;
			if (ev.key === 'f' || ev.key === 'F') { toggleFullscreen(); ev.preventDefault(); return; }
			var cmd = KEYS[ev.key];
			if (cmd) { send({ cmd: cmd }); ev.preventDefault(); }
		});

		// Pointer: click and hover on menu buttons
		function toFraction(ev) {
			var r = video.getBoundingClientRect();
			var vw = video.videoWidth || 16, vh = video.videoHeight || 9;
			var scale = Math.min(r.width / vw, r.height / vh);
			var w = vw * scale, h = vh * scale;
			var ox = r.left + (r.width - w) / 2, oy = r.top + (r.height - h) / 2;
			var fx = (ev.clientX - ox) / w, fy = (ev.clientY - oy) / h;
			return (fx < 0 || fx > 1 || fy < 0 || fy > 1) ? null : { fx: fx, fy: fy };
		}
		video.addEventListener('click', function (ev) {
			var p = toFraction(ev);
			if (p) send({ cmd: 'click', fx: p.fx, fy: p.fy });
			root.focus();
		});
		video.addEventListener('mousemove', function (ev) {
			var now = Date.now();
			if (now - lastMove < 120) return;
			lastMove = now;
			var p = toFraction(ev);
			if (p) send({ cmd: 'move', fx: p.fx, fy: p.fy });
		});

		function toggleFullscreen() {
			if (document.fullscreenElement) document.exitFullscreen();
			else if (stage.requestFullscreen) root.requestFullscreen();
		}

		window.addEventListener('beforeunload', function () {
			if (sess && service) {
				fetch(service + '/api/session/' + sess.sid + '?key=' + encodeURIComponent(sess.key), { method: 'DELETE', keepalive: true });
			}
		});
	}
})();
